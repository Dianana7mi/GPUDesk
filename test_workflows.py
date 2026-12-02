"""Offline regression checks for paid actions, the public API shape and instance transitions."""

import unittest
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import patch

import requests

import gpuhawk_core as core
from cloning import GIB, CloneCoordinator, CloneSettings, host_rejection, matching_host, watch_clone
from instances import watch_instance


def vm(status="shutdown", mode="gpu", idle=1):
    return {"uuid": "instance-1", "name": "训练环境", "status": status, "start_mode": mode,
            "charge_type": "payg", "req_gpu_amount": 1, "gpu_idle_num": idle, "gpu_all_num": 8}


class FakeAutoDL:
    def __init__(self, states):
        self.states = iter(states)
        self.actions = []

    def instances(self, _cancelled):
        return [dict(vm(), uuid="other"), next(self.states)]

    def instance_snapshot(self, _uuid):
        return {"payg_price": 2399}

    def power(self, uuid, on):
        self.actions.append((uuid, on))


class WorkflowTests(unittest.TestCase):
    def monitor(self, api, *, restart=True, max_hourly=0, automatic=True, stop=None, report=None):
        return watch_instance(
            api, "instance-1", 0, automatic, restart, max_hourly, stop or Event(),
            report or (lambda _: None), lambda *_: None, wait_limit=1, state_interval=0,
        )

    def test_start_stopped_instance_and_wait_for_gpu_mode(self):
        api = FakeAutoDL([vm(), vm("starting"), vm("running")])
        self.assertTrue(self.monitor(api)[0])
        self.assertEqual(api.actions, [("instance-1", True)])

    def test_restart_only_after_shutdown_and_fresh_capacity(self):
        api = FakeAutoDL([vm("running", "non_gpu"), vm("shutting_down"), vm(idle=0),
                          vm(idle=0), vm(), vm("running")])
        self.assertTrue(self.monitor(api)[0])
        self.assertEqual(api.actions, [("instance-1", False), ("instance-1", True)])

    def test_monitor_only_and_cancel_do_not_write(self):
        api = FakeAutoDL([vm()])
        stop = Event()
        confirmed, _ = self.monitor(api, automatic=False, stop=stop, report=lambda _: stop.set())
        self.assertFalse(confirmed)
        self.assertEqual(api.actions, [])

    def test_hourly_cap_before_shutdown(self):
        api = FakeAutoDL([vm("running", "non_gpu")])
        with self.assertRaisesRegex(RuntimeError, "超过"):
            self.monitor(api, max_hourly=2.0)
        self.assertEqual(api.actions, [])

    def test_timeout_does_not_repeat_boot(self):
        api = FakeAutoDL([vm()])
        api.power = unittest.mock.Mock(side_effect=requests.Timeout)
        with self.assertRaisesRegex(RuntimeError, "结果未知"):
            self.monitor(api)
        api.power.assert_called_once_with("instance-1", on=True)

    def test_order_marker_blocks_retry_until_cleared(self):
        with TemporaryDirectory(ignore_cleanup_errors=False) as folder, patch.object(core, "APP_DIR", Path(folder)):
            submit = unittest.mock.Mock(side_effect=requests.Timeout)
            with self.assertRaises(core.OrderUncertain):
                core.order_guard(submit)
            with self.assertRaises(core.OrderUncertain):
                core.order_guard(submit)
            submit.assert_called_once()
            core.clear_pending_order()
            self.assertEqual(core.order_guard(lambda: "order-1"), "order-1")
            self.assertEqual(core.order_guard(lambda: "order-2"), "order-2")

    def test_rental_filters_unknown_price_and_keeps_dry_run_read_only(self):
        api = unittest.mock.Mock()
        api.gpu_table.return_value = {"RTX 4090": {"idle": 2}}
        api.machines.return_value = [
            {"machine_id": "unknown"}, {"machine_id": "expensive", "payg_price": 3000},
            {"machine_id": "eligible", "payg_price": 1800},
        ]
        args = SimpleNamespace(region=None, gpu="RTX 4090", num=1, max_price=2,
                               dry_run=True, image="img", private_image="")
        groups = {"region": ("测试区", ["test-1"])}
        self.assertIsNone(core.try_grab(api, args, groups, log=lambda _: None))
        api.create_payg.assert_not_called()
        args.dry_run = False
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            result = core.try_grab(api, args, groups, log=lambda _: None)
        self.assertEqual(result["machine_id"], "eligible")
        self.assertEqual(api.create_payg.call_args.args, ("eligible", 1, "img", ""))
        self.assertRegex(api.create_payg.call_args.kwargs["instance_name"], r"^GPUDesk-[0-9a-f]{12}$")

    def test_authenticated_frontend_contract(self):
        api = core.AutoDL("fixture", sub_user=True)
        response = unittest.mock.Mock(status_code=200)
        response.json.return_value = {"code": "Success", "data": {"list": [vm()], "max_page": 1}}
        with patch.object(api.s, "request", return_value=response) as request:
            self.assertEqual(api.instances(), [vm()])
            self.assertTrue(request.call_args.args[1].endswith("/api/v1/sub_user/instance"))
            self.assertEqual(request.call_args.kwargs["json"]["page_index"], 1)
            api.power("instance-1", on=True)
            self.assertTrue(request.call_args.args[1].endswith("/api/v1/sub_user/instance/power_on"))
            self.assertEqual(request.call_args.kwargs["json"], {"instance_uuid": "instance-1"})
        api.s.close()

    def test_clone_waits_for_selected_host_and_submits_once(self):
        source = dict(vm(), region_sign="region-1", machine_id="old",
                      usage_info={"data_disk_used_size": 10 * GIB})
        snapshot = {"image": {"image_type": "public", "image_name": "torch", "cuda_version": 124}}
        old = {"machine_id": "old", "region_sign": "region-1", "gpu_name": "RTX 4090",
               "gpu_idle_num": 4, "payg_price": 1000, "highest_cuda_version": "12.9",
               "max_instance_disk_size": 50 * GIB}
        selected = dict(old, machine_id="target")
        other = dict(old, machine_id="other")
        settings = CloneSettings("instance-1", "RTX 4090", "target", 2, 2.0, True, 0, 0)
        api = unittest.mock.Mock()
        api.instances.return_value = [source]
        api.region_groups.return_value = {"region": ("测试区", ["region-1"])}
        api.instance_snapshot.return_value = snapshot
        api.machine_pages.side_effect = [[[
            old, other, dict(selected, gpu_idle_num=1), dict(selected, payg_price=1001),
            dict(selected, highest_cuda_version="12.3"),
        ]], [[selected]]]
        api.clone_target.return_value = selected
        api.machine_online.return_value = True
        api.clone_payg.return_value = "new-instance"
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            result = watch_clone(api, settings, Event(), lambda _: None, lambda _: None)
        self.assertEqual(result["uuid"], "new-instance")
        self.assertEqual(api.clone_payg.call_args.args, (source, snapshot, "target", 2, True, 0))
        self.assertRegex(api.clone_payg.call_args.kwargs["instance_name"], r"^GPUDesk-[0-9a-f]{12}$")
        self.assertFalse(matching_host(dict(selected, region_sign="wrong"), source, snapshot, ["region-1"], settings))
        api.power.assert_not_called()

    def test_running_clone_source_does_not_submit(self):
        api = unittest.mock.Mock()
        api.instances.return_value = [vm("running")]
        settings = CloneSettings("instance-1", "RTX 4090", "", 1, 2.0, False, 0, 0)
        with self.assertRaisesRegex(RuntimeError, "保持关机"):
            watch_clone(api, settings, Event(), lambda _: None, lambda _: None)
        api.clone_payg.assert_not_called()

    def test_clone_request_uses_web_clone_endpoint_and_disk_settings(self):
        api = core.AutoDL("fixture", sub_user=True)
        with patch.object(api, "_call", return_value="new") as call:
            source = dict(vm(), private_image_uuid="priv")
            snapshot = {"image": {"image_type": "private"}}
            self.assertEqual(api.clone_payg(source, snapshot, "target", 2, True, 1024 ** 3, "Ticket"), "new")
        args, kwargs = call.call_args
        self.assertEqual(args, ("POST", "/order/instance/clone/payg"))
        body = kwargs["json"]
        self.assertEqual(body["instance_uuid"], "instance-1")
        self.assertEqual(body["instance_info"]["private_image_uuid"], "priv")
        self.assertEqual(body["instance_info"]["instance_name"], "Ticket")
        self.assertTrue(body["instance_info"]["copy_data_disk_after_clone"])
        self.assertEqual(body["price_info"]["expand_data_disk"], 1024 ** 3)
        self.assertEqual(body["price_info"]["num"], 2)
        api.s.close()

    def test_clone_tasks_for_one_source_wait_until_previous_copy_finishes(self):
        source = dict(vm(), region_sign="zone", machine_id="source",
                      usage_info={"data_disk_used_size": 10 * GIB})
        target = dict(vm(), uuid="previous", status="running")
        copying = dict(target, additional_info={"copy_data_disk_after_clone_status": "Running"})
        host = {"machine_id": "other", "region_sign": "zone", "gpu_name": "RTX 5090",
                "gpu_idle_num": 2, "payg_price": 1500, "max_instance_disk_size": 50 * GIB}
        settings = CloneSettings("instance-1", "RTX 5090", "", 2, 4.0, True, 0, 0)
        coordinator = CloneCoordinator()
        coordinator.inflight["instance-1"] = "previous"
        api = unittest.mock.Mock()
        api.instances.side_effect = [[source], [source], [source, copying], [source, target]]
        api.region_groups.return_value = {"zone": ("测试区", ["zone"])}
        api.instance_snapshot.return_value = {"image": {"image_type": "public", "image_name": "torch"}}
        api.machine_pages.side_effect = lambda *_: iter([[host]])
        api.clone_target.return_value = host
        api.machine_online.return_value = True
        api.clone_payg.return_value = "next"
        logs = []
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            result = watch_clone(api, settings, Event(), lambda _: None, logs.append, coordinator)
        self.assertEqual(result["uuid"], "next")
        self.assertEqual(coordinator.inflight["instance-1"], "next")
        self.assertEqual(sum("上一笔" in line for line in logs), 2)
        api.clone_payg.assert_called_once()

    def test_two_card_offer_requires_eligible_single_host(self):
        api = unittest.mock.Mock()
        api.gpu_table.return_value = {"RTX 5090": {"idle": 2}}
        api.machines.side_effect = [[], [{"machine_id": "eligible", "payg_price": 2000}]]
        args = SimpleNamespace(region=None, gpu="RTX 5090", num=2, max_price=2,
                               dry_run=True, image="img", private_image="")
        groups = {"zone": ("测试区", ["zone"])}
        offers = []
        for _ in range(2):
            core.try_grab(api, args, groups, log=lambda _: None, on_offer=lambda _, value: offers.append(value))
        self.assertEqual(offers, [{}, {"machine": "eligible", "price": 2.0}])
        self.assertEqual(api.machines.call_args.args, (["zone"], "RTX 5090", 2))
        api.create_payg.assert_not_called()

    def test_busy_paid_submission_keeps_other_job_eligible_for_next_round(self):
        api = unittest.mock.Mock()
        api.gpu_table.return_value = {"A800": {"idle": 1}}
        api.machines.return_value = [{"machine_id": "eligible", "payg_price": 1000}]
        args = SimpleNamespace(region=None, gpu="A800", num=1, max_price=2,
                               dry_run=False, image="img", private_image="")
        groups = {"zone": ("测试区", ["zone"])}
        with patch.object(core, "order_guard", side_effect=core.OrderBusy):
            self.assertIsNone(core.try_grab(api, args, groups, log=lambda _: None))
        api.create_payg.assert_not_called()

    def test_unknown_paid_request_resolves_only_on_exact_instance_match(self):
        api = unittest.mock.Mock()
        api.gpu_table.return_value = {"A800": {"idle": 1}}
        api.machines.return_value = [{"machine_id": "target", "payg_price": 1000}]
        api.create_payg.side_effect = requests.Timeout
        args = SimpleNamespace(gpu="A800", num=1, dry_run=False, region=None, max_price=2,
                               image="img", private_image="")
        groups = {"zone": ("测试区", ["zone"])}
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            with self.assertRaises(core.OrderUncertain):
                core.try_grab(api, args, groups, log=lambda _: None)
            record = core.pending_order()
            name = api.create_payg.call_args.kwargs["instance_name"]
            self.assertEqual(record["name"], name)
            match = dict(vm("starting"), name=name, machine_id="target")
            api.instances.return_value = [dict(match, req_gpu_amount=2), dict(match, machine_id="other")]
            self.assertEqual(core.reconcile_pending_order(api)[0], "waiting")
            self.assertEqual(core.pending_order(), record)
            api.instances.return_value.append(match)
            self.assertEqual(core.reconcile_pending_order(api)[0], "resolved")
            api.instances.assert_called_with(name=name)
            self.assertIsNone(core.pending_order())
        api.create_payg.assert_called_once()

    def test_legacy_marker_requires_manual_resolution(self):
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            db = sqlite3.connect(Path(folder) / "orders.sqlite3")
            with db:
                db.execute("CREATE TABLE pending_order (id INTEGER PRIMARY KEY)")
                db.execute("INSERT INTO pending_order VALUES (1)")
            db.close()
            api = unittest.mock.Mock()
            self.assertEqual(core.reconcile_pending_order(api)[0], "legacy")
            api.instances.assert_not_called()
            self.assertEqual(core.pending_order(), {})
            core.clear_pending_order({})
            self.assertIsNone(core.pending_order())

    def test_reconciliation_does_not_clear_a_replaced_pending_order(self):
        api = unittest.mock.Mock()
        old = core.new_order_record("clone", "target", "A800", 1, "source")
        latest = core.new_order_record("rent", "other", "RTX 5090", 2)

        def record_timeout(record):
            with self.assertRaises(core.OrderUncertain):
                core.order_guard(unittest.mock.Mock(side_effect=requests.Timeout), record)

        def match_replaced_order(record, _item):
            core.clear_pending_order(record)
            record_timeout(latest)

        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            record_timeout(old)
            api.instances.return_value = [dict(vm("running"), name=old["name"], machine_id="target")]
            self.assertEqual(core.reconcile_pending_order(api, match_replaced_order)[0], "changed")
            self.assertEqual(core.pending_order(), {**latest, "failure": "提交请求超时"})

    def test_clone_checks_used_bytes_expansion_and_host_instance_slots(self):
        source = {"machine_id": "source", "usage_info": {"data_disk_used_size": 65 * GIB}}
        snapshot = {"image": {"cuda_version": "12.4"},
                    "machine_info_snapshot": {"max_instance_disk_size": 100 * GIB}}
        settings = CloneSettings("instance-1", "A800", "", 1, 2, True, 20 * GIB, 0)
        machine = {"machine_id": "target", "region_sign": "zone", "gpu_name": "A800", "gpu_idle_num": 1,
                   "payg_price": 1000, "max_instance_num": 3, "binding_instance_num": 2,
                   "max_instance_disk_size": 50 * GIB, "max_data_disk_expand_size": 20 * GIB,
                   "highest_cuda_version": "12.4"}
        self.assertTrue(matching_host(machine, source, snapshot, ["zone"], settings))
        for update, message in [
            ({"binding_instance_num": 3}, "实例名额已满"),
            ({"max_data_disk_expand_size": 19 * GIB}, "剩余可扩容"),
            ({"max_instance_disk_size": 40 * GIB}, "小于源数据"),
            ({"max_instance_disk_size": 0}, "容量信息"),
            ({"highest_cuda_version": "12.3"}, "CUDA"),
        ]:
            with self.subTest(update=update):
                self.assertIn(message, host_rejection(dict(machine, **update), source, snapshot, ["zone"], settings))
        self.assertIn("小于源数据", host_rejection(machine, {"machine_id": "source"}, snapshot, ["zone"], settings))

    def test_clone_rechecks_disk_and_online_state_before_paid_request(self):
        source = dict(vm(), region_sign="zone", machine_id="source",
                      usage_info={"data_disk_used_size": 40 * GIB})
        candidate = {"machine_id": "target", "region_sign": "zone", "gpu_name": "A800",
                     "gpu_idle_num": 1, "payg_price": 1500, "max_instance_disk_size": 50 * GIB}
        settings = CloneSettings("instance-1", "A800", "", 1, 2.0, True, 0, 0)
        api = unittest.mock.Mock()
        api.instances.return_value = [source]
        api.region_groups.return_value = {"zone": ("测试区", ["zone"])}
        api.instance_snapshot.return_value = {"image": {}}
        api.machine_pages.side_effect = lambda *_: iter([[candidate]])
        api.clone_target.side_effect = [dict(candidate, max_instance_disk_size=30 * GIB), candidate, candidate]
        api.machine_online.side_effect = [False, True]
        api.clone_payg.return_value = "new"
        logs = []
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            self.assertEqual(watch_clone(api, settings, Event(), lambda _: None, logs.append)["uuid"], "new")
        self.assertTrue(any("小于源数据" in line for line in logs))
        self.assertEqual(api.clone_target.call_count, 3)
        self.assertEqual(api.machine_online.call_count, 2)
        api.clone_payg.assert_called_once()

    def test_clone_keeps_watching_after_a_definitive_capacity_rejection(self):
        source = dict(vm(), region_sign="zone", machine_id="source",
                      usage_info={"data_disk_used_size": 40 * GIB})
        first = {"machine_id": "target-a", "region_sign": "zone", "gpu_name": "A800",
                 "gpu_idle_num": 1, "payg_price": 1000, "max_instance_disk_size": 50 * GIB}
        second = dict(first, machine_id="target-b")
        settings = CloneSettings("instance-1", "A800", "", 1, 2.0, True, 0, 0)
        api = unittest.mock.Mock()
        api.instances.return_value = [source]
        api.region_groups.return_value = {"zone": ("测试区", ["zone"])}
        api.instance_snapshot.return_value = {"image": {}}
        api.machine_pages.side_effect = [[[first]], [[second]]]
        api.clone_target.side_effect = [first, second]
        api.machine_online.return_value = True
        api.clone_payg.side_effect = [core.ApiError("InvalidParams", "目标主机数据盘剩余空间不足"), "new"]
        logs = []
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            self.assertEqual(watch_clone(api, settings, Event(), lambda _: None, logs.append)["machine_id"], "target-b")
            self.assertIsNone(core.pending_order())
        self.assertTrue(any("磁盘或扩容容量不足" in line and "继续监控" in line for line in logs))
        self.assertEqual([call.args[2] for call in api.clone_payg.call_args_list], ["target-a", "target-b"])

    def test_uncertain_order_persists_reason_and_redacts_auth(self):
        api = unittest.mock.Mock()
        api.instances.return_value = []
        record = core.new_order_record("clone", "target", "A800", 1, "source")
        error = core.ApiError("ServerError", "目标主机数据盘空间不足 Bearer hidden-test-secret", "request-123")
        with TemporaryDirectory() as folder, patch.object(core, "APP_DIR", Path(folder)):
            with self.assertRaisesRegex(core.OrderUncertain, "目标主机数据盘空间不足"):
                core.order_guard(unittest.mock.Mock(side_effect=error), record)
            current = core.pending_order()
            self.assertIn("request-123", current["failure"])
            self.assertNotIn("hidden-test-secret", current["failure"])
            self.assertIn("目标主机数据盘空间不足", core.reconcile_pending_order(api)[1])


if __name__ == "__main__":
    unittest.main()
