"""共通契約の状態機械。実装やSDK呼び出しの検査を代替しない。"""

import copy
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from data import epoch_nanoseconds, resolve_pointer


@dataclass
class Aggregate:
    head: int | None = None
    journal: dict = field(default_factory=dict)
    snapshot: dict | None = None
    history: dict = field(default_factory=dict)


@dataclass
class ReplayReport:
    checked: int = 0
    skipped: list = field(default_factory=list)


# 期限切れ方式（ttl）と変更フィードを提供しない保存先。Spanner は期限切れ方式を提供するが、変更フィードは提供しない。
NO_TTL_BACKENDS = {"memory", "sqlite", "bigtable"}
NO_CHANGE_FEED_BACKENDS = {"memory", "sqlite", "spanner", "bigtable"}
# Bigtable の封筒の上限（BT-16）。最小は、manifest と payload が空の最も短い封筒（スナップショット）の固定部分 17 バイト。
BIGTABLE_ENVELOPE_LIMIT_DEFAULT = 1048576
BIGTABLE_ENVELOPE_LIMIT_MAXIMUM = 8388608
BIGTABLE_SMALLEST_ENVELOPE = 17
# DynamoDB の項目上限（D-7）。
ITEM_SIZE_LIMIT = 400 * 1024
# 数値は rs・go・java が常に 21 バイト、js が型の 1 バイト + 10 進の桁数 + 2 バイトと数える。
FIXED_NUMBER_BYTES = 21


def attribute_size(value, type_tag, number_bytes):
    """属性値の上界。S は UTF-8、B は生のバイト数（値は数）、L と M は 3 バイトと要素ごとの 1 バイトを足す。"""
    kind, body = value
    if kind == "S":
        return type_tag + len(body.encode("utf-8"))
    if kind == "B":
        return type_tag + body
    if kind == "N":
        return number_bytes(body)
    if kind == "L":
        return (
            type_tag
            + 3
            + sum(
                1 + attribute_size(element, type_tag, number_bytes) for element in body
            )
        )
    return type_tag + 3 + len(body) + item_size(body, type_tag, number_bytes)


def item_size(item, type_tag, number_bytes):
    return sum(
        len(name.encode("utf-8")) + attribute_size(value, type_tag, number_bytes)
        for name, value in item.items()
    )


def item_size_bounds(items):
    def fixed(_):
        return FIXED_NUMBER_BYTES

    def digits(number):
        return 1 + len(number) + 2

    return [
        tuple(sorted((item_size(item, 0, fixed), item_size(item, 1, digits))))
        for item in items
    ]


def aid(identifier):
    return identifier["type_name"] + "-" + identifier["value"]


def envelope(value):
    return dict(value, manifest=value.get("manifest", ""))


def error(category, rule=None):
    result = {"error": {"category": category}}
    if rule:
        result["error"]["rule"] = rule
    return result


def equal_json(left, right):
    """JSONの真偽値と数値を区別し、数値の表記差とオブジェクト順を無視する。"""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            equal_json(left[k], right[k]) for k in left
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            equal_json(a, b) for a, b in zip(left, right)
        )
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return type(left) is type(right) and left == right


class Model:
    def __init__(self, case):
        self.case = case
        self.store = case["store"]
        self.events = case["fixtures"]["events"]
        self.snapshots = case["fixtures"]["snapshots"]
        # 1つ目のストアは予約名 primary。共有したストアは同じ辞書を指し、新規のストアは空の辞書を持つ。
        self.stores = {"primary": {}}
        self.written = {}
        self.read_results = {}
        self.clock = case.get("clock", {}).get("epoch_seconds")
        self.notifications = []
        self.targets = []
        # 別の接続が持ち続ける書き込みのロック（SQLite の場面だけ）。ファイル全体に1つで、ストアごとではない。
        self.write_locked = False
        self.seed(case.get("seed", {}).get("items", []))

    def state(self, identifier, store="primary"):
        return self.stores[store].setdefault(identifier, Aggregate())

    def seed(self, items):
        for item in items:
            values = item["values"]
            identifier = values["aid"]
            if identifier == "__config__":
                continue
            state = self.state(identifier)
            seq = int(values["seq_nr"])
            if item["table"] == "head":
                state.head = seq
            elif item["table"] == "journal":
                seconds, nanoseconds = divmod(int(values["occurred_at"]), 10**9)
                time = datetime(1970, 1, 1, tzinfo=timezone.utc) + timedelta(
                    seconds=seconds
                )
                type_name, value = identifier.split("-", 1)
                state.journal[seq] = {
                    "aggregate_id": {"type_name": type_name, "value": value},
                    "seq_nr": seq,
                    "manifest": values["manifest"],
                    "occurred_at": time.strftime("%Y-%m-%dT%H:%M:%S")
                    + f".{nanoseconds:09d}Z",
                    "payload": item["binary_json"]["payload"],
                }
            elif int(values["skey"]) == 0:
                state.snapshot = {
                    "seq_nr": seq,
                    "manifest": values["manifest"],
                    "aggregate": item["binary_json"]["payload"],
                }
            else:
                state.history[seq] = int(values["ttl"]) if "ttl" in values else None

    def initialize(self):
        if self.store["retention_count"] == 0:
            return error("configuration")
        # メモリ（MEM-3・MEM-12・MEM-13）、SQLite（SQ-11・SQ-20）、Bigtable（BT-13・BT-17）は期限切れ方式と変更フィードを、
        # Spanner（SPN-17）は変更フィードを提供しない。
        backends = self.case["backends"]
        if len(backends) == 1 and (
            (self.store["retention_mode"] == "ttl" and backends[0] in NO_TTL_BACKENDS)
            or (
                self.store.get("change_feed", False)
                and backends[0] in NO_CHANGE_FEED_BACKENDS
            )
        ):
            return error("configuration")
        # Spanner の TTL の猶予は正の日数（SPN-16）。Bigtable の封筒の上限は最小の封筒以上、最大以下（BT-16）。
        if backends == ["spanner"] and self.store.get("ttl_grace_days", 1) <= 0:
            return error("configuration")
        if (
            backends == ["bigtable"]
            and not BIGTABLE_SMALLEST_ENVELOPE
            <= self.envelope_limit()
            <= BIGTABLE_ENVELOPE_LIMIT_MAXIMUM
        ):
            return error("configuration")
        faults = [f for f in self.case.get("faults", []) if f["operation"] == 0]
        for fault in faults:
            if fault["kind"] == "sdk-error":
                if fault["phase"] == "configuration-create" and fault["details"].get(
                    "install_items"
                ):
                    configs = fault["details"]["install_items"]
                    return self.config_result(configs)
                return error("storage")
            if fault["kind"] == "sdk-response" and fault["details"].get(
                "unprocessed_keys"
            ):
                if fault["repeat"]["mode"] == "until-operation-finishes" or (
                    "retry_limit" in self.store
                    and fault["repeat"]["count"] > self.store["retry_limit"]
                ):
                    return error("storage")
        seed = self.case.get("seed", {})
        if "configuration" in seed:
            return self.stored_configuration_result(seed)
        return self.config_result(seed.get("items", []))

    def envelope_limit(self):
        return self.store.get("envelope_limit_bytes", BIGTABLE_ENVELOPE_LIMIT_DEFAULT)

    def stored_configuration_result(self, seed):
        """保存先に記録した設定と、クライアントの設定の照合。store_id は照合しない。保存先ごとにプロファイルが定める。"""
        backend = self.case["backends"][0]
        if backend == "spanner":
            matches = self.spanner_configuration_matches(
                seed["configuration"], seed["row_deletion_policy_days"]
            )
        elif backend == "bigtable":
            matches = self.bigtable_configuration_matches(seed["configuration"])
        else:
            matches = self.sqlite_configuration_matches(seed["configuration"])
        return {"result": "success"} if matches else error("configuration")

    def common_configuration_matches(self, stored):
        return (
            stored["layout_version"] == self.store.get("layout_version", 1)
            and stored["keep_snapshot_count"] == self.store["retention_count"]
            and stored["retention_mode"] == self.store["retention_mode"]
        )

    def sqlite_configuration_matches(self, stored):
        """SQ-2・SQ-19・SQ-20"""
        return (
            self.common_configuration_matches(stored)
            and stored["change_feed_enabled"] == 0
        )

    def spanner_configuration_matches(self, stored, policy_days):
        """SPN-2・SPN-16・SPN-17。TTL の猶予の日数は、クライアント・config・行削除ポリシーで一致する正の日数。"""
        if (
            not self.common_configuration_matches(stored)
            or stored["change_feed_enabled"]
        ):
            return False
        if self.store["retention_mode"] != "ttl":
            return stored["ttl_grace_days"] is None and policy_days is None
        days = {self.store.get("ttl_grace_days"), stored["ttl_grace_days"], policy_days}
        return len(days) == 1 and None not in days and next(iter(days)) > 0

    def bigtable_configuration_matches(self, stored):
        """BT-D1・BT-16。journal と head の config:metadata を両方照合し、クライアントの設定とも一致させる。"""
        journal, head = stored["journal"], stored["head"]
        return (
            journal == head
            and self.common_configuration_matches(journal)
            and journal["envelope_limit_bytes"] == self.envelope_limit()
        )

    @staticmethod
    def config_result(items):
        configs = [i["values"] for i in items if i["values"]["aid"] == "__config__"]
        if configs and (
            len(configs) != 3
            or len({c["store_id"] for c in configs}) != 1
            or any(c["layout_version"] != "1" for c in configs)
        ):
            return error("configuration")
        return {"result": "success"}

    @staticmethod
    def fault_error(fault, event=None):
        if fault["kind"] == "serialization-error":
            return error("serialization")
        if fault["kind"] == "storage-error":
            return error("storage")
        if fault["kind"] != "sdk-error":
            return None
        reasons = fault["details"].get("cancellation_reasons", [])
        # 理由が複数の項目に付いたときは、TransactionConflict、ヘッドの条件不成立、ジャーナルの条件不成立の順に見る（dynamodb.md 6.2、P-43）
        if any(reason["code"] == "TransactionConflict" for reason in reasons):
            return error("optimistic-lock")
        failed = {
            reason["target"]
            for reason in reasons
            if reason["code"] == "ConditionalCheckFailed"
        }
        head = next(
            (
                reason
                for reason in reasons
                if reason["code"] == "ConditionalCheckFailed"
                and reason["target"] == "head"
            ),
            None,
        )
        if head is not None:
            if event["seq_nr"] == 1:
                return error("optimistic-lock")
            old = head["old_head_seq_nr"] or 0
            return (
                error("optimistic-lock")
                if event["seq_nr"] <= old
                else error("contract-violation", "W-8")
            )
        if "journal" in failed:
            return error("optimistic-lock")
        return error("storage")

    def validate_write(self, event, snapshot):
        aggregate = event["aggregate_id"]
        if "-" in aggregate["type_name"]:
            return error("contract-violation", "T-11")
        if len(aid(aggregate).encode("utf-8")) > 1024:
            return error("contract-violation", "T-12")
        seq = event["seq_nr"]
        if not 0 <= seq <= 2**53 - 1:
            return error("contract-violation", "T-9")
        if seq == 0:
            return error("contract-violation", "W-6")
        if not -(2**63) <= epoch_nanoseconds(event["occurred_at"]) <= 2**63 - 1:
            return error("contract-violation", "T-13")
        if snapshot is not None and snapshot["seq_nr"] != seq:
            return error("contract-violation", "W-9")
        return None

    def oversize(self, event, snapshot):
        """D-7。言語ごとに違う上界の数え方（item_size_bounds）が、どれも上限超過と判断する場合だけ真にする。
        どれも上限以下と判断する場合は偽にする。判断が割れる範囲は、ケースを置けないので例外にする。"""
        bounds = item_size_bounds(self.dynamodb_items(event, snapshot))
        if any(smallest > ITEM_SIZE_LIMIT for smallest, _ in bounds):
            return True
        if all(largest <= ITEM_SIZE_LIMIT for _, largest in bounds):
            return False
        raise ValueError(
            "D-7 の境界が言語ごとの上界で割れる範囲にある。上限超過か上限以下かを、全言語の上界が一致して判断できる位置に置くこと"
        )

    def dynamodb_items(self, event, snapshot):
        """書き込む前に検査する項目（journal・head・スナップショット）の属性値。payload は JSON のバイト数で表す。"""

        def length(value):
            return len(
                json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )

        identifier = aid(event["aggregate_id"])
        seq_nr = ("N", str(event["seq_nr"]))
        millis = epoch_nanoseconds(event["occurred_at"]) // 1_000_000
        metadata = {
            "seq_nr": seq_nr,
            "occurred_at": ("N", str(epoch_nanoseconds(event["occurred_at"]))),
            "manifest": ("S", event.get("manifest", "")),
            "payload": ("B", length(event["payload"])),
        }
        items = [
            {"aid": ("S", identifier), **metadata},
            {
                "aid": ("S", identifier),
                "type_name": ("S", event["aggregate_id"]["type_name"]),
                "seq_nr": seq_nr,
                "events": ("L", [("M", metadata)]),
            },
        ]
        if snapshot is not None:
            snapshot_seq_nr = ("N", str(snapshot["seq_nr"]))
            current = {
                "aid": ("S", identifier),
                "skey": ("N", "0"),
                "seq_nr": snapshot_seq_nr,
                "manifest": ("S", snapshot.get("manifest", "")),
                "payload": ("B", length(snapshot["aggregate"])),
                "last_updated_at": ("N", str(millis)),
            }
            items.append(current)
            if self.store.get("retention_count") is not None:
                items.append(
                    {
                        **current,
                        "skey": snapshot_seq_nr,
                        "active_history_seq_nr": snapshot_seq_nr,
                    }
                )
        return items

    def bigtable_oversize(self, event, snapshot, limit):
        """BT-16: 封筒の大きさの下限の見積り（固定部分 + 文字列のバイト数 + 空白なしの JSON の payload）が上限を超える。"""

        def length(value):
            return len(value.encode("utf-8"))

        def binary(value):
            return len(
                json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(
                    "utf-8"
                )
            )

        event_size = (
            27
            + length(aid(event["aggregate_id"]))
            + length(event.get("manifest", ""))
            + binary(event["payload"])
        )
        snapshot_size = (
            0
            if snapshot is None
            else 17
            + length(snapshot.get("manifest", ""))
            + binary(snapshot["aggregate"])
        )
        return max(event_size, snapshot_size) > limit

    def write(self, args, faults, store="primary", index=None):
        event = self.events[args["event"]]
        snapshot = self.snapshots[args["snapshot"]] if "snapshot" in args else None
        failure = self.validate_write(event, snapshot)
        if failure:
            return failure
        for fault in faults:
            if fault["phase"] in {"serialize-event", "serialize-snapshot"}:
                failure = self.fault_error(fault, event)
                if failure:
                    return failure
        if self.case["backends"] == ["dynamodb"] and self.oversize(event, snapshot):
            return error("contract-violation")
        # Bigtable の封筒の上限を超える入力は、書き込み前に規則 BT-16 の契約違反として拒否する。
        if self.case["backends"] == ["bigtable"] and self.bigtable_oversize(
            event, snapshot, self.envelope_limit()
        ):
            return error("contract-violation", "BT-16")
        # 別の接続が書き込みのロックを持つ間は、入力検査と直列化の後、COMMIT の前に保存先のエラーになる（SQ-7）。
        if self.write_locked:
            return error("storage")
        # Spanner は ABORTED を上限までやり直す（SPN-7）。上限（初回を数えない）を超えた中断は何も確定せず保存先エラーにする。
        for fault in faults:
            if (
                fault["kind"] == "transaction-aborted"
                and fault["repeat"]["count"] > self.store["transaction_retry_limit"]
            ):
                return error("storage")
        for fault in faults:
            if fault["phase"] == "commit" and fault["injection"] == "replace-request":
                failure = self.fault_error(fault, event)
                if failure:
                    return failure
        state = self.state(aid(event["aggregate_id"]), store)
        seq, head = event["seq_nr"], state.head
        if (
            (seq == 1 and head is not None)
            or seq in state.journal
            or (head is not None and seq <= head)
        ):
            return error("optimistic-lock")
        if seq != (head or 0) + 1:
            return error("contract-violation", "W-8")
        # Bigtable は条件付き更新の前に直前のイベントを書き出す（BT-7 の手順 3）。失敗した追記は保存先エラーで、ヘッドは進まない。
        for fault in faults:
            if fault["phase"] == "journal-write-previous":
                if head is None:
                    raise ValueError(
                        "参照モデル: 直前のイベントがない追記に journal-write-previous の障害は差し込めない"
                    )
                return error("storage")
        # 原子的に確定し、保持はその後に行う。
        state.head = seq
        state.journal[seq] = copy.deepcopy(envelope(event))
        if index is not None:
            self.written[index] = copy.deepcopy(event["payload"])
        if snapshot is not None:
            state.snapshot = copy.deepcopy(envelope(snapshot))
            if self.store["retention_count"] is not None:
                state.history[seq] = None
                self.retain(state, seq, faults)
        # 新しい末尾の書き出しの失敗（journal-write-tail）は、確定した追記の成功を変えず、通知して後回しにする（BT-7 の手順 5）。
        # 手順 5 は末尾の書き出しの後に保持を試みるので、通知も書き出しの失敗を先に並べる。
        if any(fault["phase"] == "journal-write-tail" for fault in faults):
            self.notifications = ["journal-write-failure"] + self.notifications
        # 応答を失った条件付き更新・コミットは確定済みで、呼び出し側には成否不明の保存先エラーが返る（SPN-8・BT-7）。
        for fault in faults:
            if fault["phase"] == "commit" and fault["injection"] == "replace-response":
                failure = self.fault_error(fault, event)
                if failure:
                    return failure
        return {"result": "success"}

    def retain(self, state, written_seq, faults):
        relevant = [f for f in faults if f["phase"].startswith("retention-")]
        for fault in relevant:
            if fault["phase"] == "retention-query" and self.fault_error(fault):
                self.notifications = ["retention-failure"]
                return
        candidates = {seq for seq, ttl in state.history.items() if ttl is None}
        for fault in relevant:
            if "history_pages" in fault["details"]:
                candidates = {
                    seq for page in fault["details"]["history_pages"] for seq in page
                }
                if not candidates <= state.history.keys():
                    raise ValueError("参照モデル: 履歴応答に未保存の番号がある")
                if (
                    fault["details"].get("omit_just_written_history", False)
                    and written_seq in candidates
                ):
                    raise ValueError(
                        "参照モデル: omit_just_written_historyと履歴ページが不一致"
                    )
        candidates.add(written_seq)
        self.targets = sorted(candidates, reverse=True)[self.store["retention_count"] :]
        for fault in relevant:
            if fault["phase"] != "retention-query" and self.fault_error(fault):
                self.notifications = ["retention-failure"]
                return
        for seq in self.targets:
            if self.store["retention_mode"] == "delete":
                del state.history[seq]
            elif state.history[seq] is None:
                if self.clock is None:
                    raise ValueError("参照モデル: TTLの時計が未指定")
                state.history[seq] = self.clock + self.store["ttl_grace_seconds"]

    def create_store(self, args):
        if args["name"] in self.stores:
            raise ValueError(f"参照モデル: ストア名が重複: {args['name']}")
        if args["storage"] == "shared":
            self.stores[args["name"]] = self.stores[args["shared_with"]]
        else:
            self.stores[args["name"]] = {}
        return {"result": "success"}

    def mutate_payload(self, payload, args):
        container, key = resolve_pointer(payload, args["pointer"])
        container[key] = copy.deepcopy(args["value"])
        return {"result": "success"}

    def mutate_read_payload(self, args):
        wanted = self.events[args["event"]]
        returned = self.read_results[args["operation"]]
        for event in returned:
            if (
                event["aggregate_id"] == wanted["aggregate_id"]
                and event["seq_nr"] == wanted["seq_nr"]
            ):
                return self.mutate_payload(event["payload"], args)
        raise ValueError(
            f"参照モデル: 操作{args['operation']}の取得結果に{args['event']}がない"
        )

    def execute(self, step, faults, index):
        self.notifications, self.targets = [], []
        self.clock = step.get("clock_epoch_seconds", self.clock)
        store = step.get("store", "primary")
        if step["op"] == "createStore":
            return self.create_store(step["arguments"])
        if step["op"] == "holdWriteLock":
            if self.write_locked:
                raise ValueError(
                    f"参照モデル: すでに持っているロックをもう一度持つ操作: {index}"
                )
            self.write_locked = True
            return {"result": "success"}
        if step["op"] == "releaseWriteLock":
            if not self.write_locked:
                raise ValueError(f"参照モデル: 持っていないロックを放す操作: {index}")
            self.write_locked = False
            return {"result": "success"}
        if step["op"] == "mutateWrittenPayload":
            return self.mutate_payload(
                self.written[step["arguments"]["operation"]], step["arguments"]
            )
        if step["op"] == "mutateReadPayload":
            return self.mutate_read_payload(step["arguments"])
        if step["op"].startswith("persist"):
            return self.write(step["arguments"], faults, store, index)
        state = self.state(aid(step["arguments"]["aggregate_id"]), store)
        old_head = state.head
        for fault in faults:
            if fault["kind"] == "read-interleave":
                interleaved = fault["details"]["interleaved_operation"]
                result = self.write(interleaved["arguments"], [])
                if result != {"result": "success"}:
                    raise ValueError("参照モデル: 差し込み追記が成立しない")
            failure = self.fault_error(fault)
            if failure:
                return failure
        if step["op"] == "getLatestSnapshotById":
            head = (
                old_head
                if any(f["kind"] == "read-interleave" for f in faults)
                else state.head
            )
            return (
                {"result": "none"}
                if head is None
                else {
                    "result": "snapshot",
                    "head_seq_nr": head,
                    "snapshot": state.snapshot,
                }
            )
        start = step["arguments"]["seq_nr"]
        events = [
            copy.deepcopy(event)
            for seq, event in sorted(state.journal.items())
            if seq >= start
        ]
        self.read_results[index] = copy.deepcopy(events)
        return {"result": "events", "events": events}

    def expected(self, expectation):
        if "error" in expectation:
            result = error(
                expectation["error"]["category"], expectation["error"].get("rule")
            )
        else:
            result = dict(expectation)
            if result.get("result") == "events":
                result["events"] = [
                    envelope(self.events[name]) for name in result["events"]
                ]
            if result.get("result") == "snapshot" and result["snapshot"] is not None:
                result["snapshot"] = envelope(self.snapshots[result["snapshot"]])
        return result

    def compare(self, actual, expected, where):
        expected = self.expected(expected)
        # 規則番号を期待しない分類だけのケースでは、モデルの番号も比較しない。
        if "error" in expected and "rule" not in expected["error"]:
            actual = error(actual["error"]["category"]) if "error" in actual else actual
        if not equal_json(actual, expected):
            # 大きいpayloadは診断文へ展開しない。
            label = lambda value: value.get("error", value.get("result"))
            raise ValueError(
                f"{where}: 参照モデルと期待が不一致: actual={label(actual)!r}, expected={label(expected)!r}"
            )

    def observe(self, step, where):
        observation = step.get("observe", {})
        if (
            "notifications" in observation
            and observation["notifications"] != self.notifications
        ):
            raise ValueError(f"{where}: 参照モデルの失敗通知と不一致")
        if "history" in observation:
            args = step["arguments"]
            identifier = (
                self.events[args["event"]]["aggregate_id"]
                if "event" in args
                else args["aggregate_id"]
            )
            history = self.state(aid(identifier), step.get("store", "primary")).history
            expected = observation["history"]
            active = {seq for seq, ttl in history.items() if ttl is None}
            marked = {seq: ttl for seq, ttl in history.items() if ttl is not None}
            if (
                active != set(expected["active"])
                or marked != {x["seq_nr"]: x["ttl"] for x in expected["marked"]}
                or set(expected["absent"]) & history.keys()
            ):
                raise ValueError(f"{where}: 参照モデルの履歴・TTL期限と不一致")
        for request in observation.get("requests", []):
            constraints = request["constraints"]
            if request["phase"] == "retention-mark":
                if (
                    "expires" in constraints
                    and constraints["expires"]
                    != self.clock + self.store["ttl_grace_seconds"]
                ):
                    raise ValueError(f"{where}: 参照モデルのTTL要求期限と不一致")
                if "target_seq_nrs" in constraints and set(
                    constraints["target_seq_nrs"]
                ) != set(self.targets):
                    raise ValueError(f"{where}: 参照モデルのTTL対象番号と不一致")


def replay(case):
    model, report = Model(case), ReplayReport()
    if "initialization" in case:
        model.compare(
            model.initialize(),
            case["initialization"]["expect"],
            case["id"] + "/initialize",
        )
        report.checked += 1
    unknown_state = None
    for index, step in enumerate(case["steps"], 1):
        where = f"{case['id']}/{index}"
        faults = [f for f in case.get("faults", []) if f["operation"] == index]
        # 送信後の保持の失敗は履歴の確定状態が仕様から決まらないため、以後も推測しない。
        for fault in faults:
            if (
                fault["injection"] == "replace-response"
                and fault["kind"] in {"sdk-error", "storage-error"}
                and fault["phase"] in {"retention-delete", "retention-mark"}
            ):
                unknown_state = "送信後の保持応答の失敗では履歴の確定状態が不明"
        if unknown_state:
            report.skipped.append((where, unknown_state))
            continue
        model.compare(model.execute(step, faults, index), step["expect"], where)
        model.observe(step, where)
        report.checked += 1
    # 項目の物理型・SDK要求・メッセージは状態機械から観測できない。
    report.skipped.append(
        (case["id"], "SDK要求・物理属性・メッセージの実装検査は実行器が担当")
    )
    return report
