"""Temporary: lite stop on Windows (W3) before the fix; removed by the fix commit."""

from conftest import py_job, wait_for

CRON = {"mode": "cron", "cron": "0 0 1 1 *"}


def test_confirm_w3_supervisor_shutdown_lets_a_running_job_finish(sub_live):
    api, d = sub_live
    code = "import time; print('start', flush=True); time.sleep(4); print('finished')"
    job = api.request("POST", "/jobs/", body={**py_job("drain", code), "schedule": CRON})
    run_id = api.request("POST", f"/jobs/{job['_id']}/run", body={"params": {}})["run_id"]
    wait_for(lambda: api.request("GET", f"/runs/{run_id}")["status"] == "running", timeout=60)
    d.supervisor.shutdown()
    run = wait_for(lambda: (r := api.request("GET", f"/runs/{run_id}"))["status"] in {"success", "failed"} and r, timeout=60)
    assert run["status"] == "success" and "finished" in run["stdout"], run
