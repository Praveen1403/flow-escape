"""Builds the DAG for a converted flow. Copied next to the DAG files, so they need only Airflow and Node.js.

One task per top-level action; a condition, loop or scope runs inside its task. Every task runs whatever
happened before it (all_done), and engine.js decides from the run-after rules whether its action runs.
What a task did is kept in XCom for the tasks after it.
"""

import json
import shutil
import subprocess
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from airflow.providers.standard.operators.python import PythonOperator
from airflow.sdk import DAG, CronTriggerTimetable, DeltaTriggerTimetable, TriggerRule, Variable
from airflow.sdk.exceptions import AirflowException, AirflowFailException, AirflowSkipException
from airflow.sdk.log import mask_secret

_STEP = str(Path(__file__).parent / "step.js")


def _node(job: dict, handlers: dict) -> dict:
    """Run step.js, answering its connector calls."""
    node = shutil.which("node")
    if not node:
        raise AirflowFailException("Node.js 22 is needed on the worker, and it was not found")
    # stderr is dropped: a crash report could quote settings
    with subprocess.Popen([node, _STEP], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, text=True, encoding="utf-8") as process:
        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        send(job)
        for line in process.stdout:
            message = json.loads(line)
            if "log" in message:
                print(message["log"])
            elif "call" in message:
                try:
                    reply = json.dumps({"outputs": handlers[message["call"]](message["inputs"])})
                except Exception as error:  # the action fails, as a connector call would
                    reply = json.dumps({"error": str(error),
                                        "status": "TimedOut" if isinstance(error, TimeoutError) else "Failed"})
                send(json.loads(reply))
            else:
                return message
    raise AirflowFailException("the step ended without a result")


def _setting(dag_id: str, key: str, secret: bool):
    value = Variable.get(f"{dag_id}.{key}", default=None)
    if secret and value:
        mask_secret(value)
    return value


def _run(flow: dict, handlers: dict, index: int, ti, dag_run, run_id, **_):
    task = flow["tasks"][index]
    last = index == len(flow["tasks"]) - 1  # end_of_flow
    state = {"actions": {}, "variables": {}, "results": {}, "runAfter": {}}
    for upstream in task["ancestors"]:  # in run order, so the latest value of a variable wins
        found = ti.xcom_pull(task_ids=upstream, key="flow")
        if found is None:
            error = AirflowException if last else AirflowSkipException
            raise error("not run: an earlier step stopped the flow, see its log")
        found = json.loads(found)
        if not found["started"]:
            ti.xcom_push(key="flow", value=json.dumps(found))
            raise AirflowSkipException("the trigger conditions were not met")
        if found["terminated"]:
            ti.xcom_push(key="flow", value=json.dumps(found))
            status = found["terminated"]["status"]
            if not last:
                raise AirflowSkipException("not run: Terminate ended the flow")
            if status != "Succeeded":
                raise AirflowException(f"Terminate ended the flow as {status}: {found['terminated']['error']}")
            return
        for key in state:
            state[key].update(found[key])

    result = _node({
        "nodes": task["nodes"], "deliver": task["deliver"], "state": state,
        # Only start_of_flow checks the trigger conditions
        "trigger": flow["trigger"] if task["id"] == "start_of_flow" else {**flow["trigger"], "conditions": []},
        "handlers": [name for name, function in handlers.items() if function],
        "settings": {key: _setting(flow["dag_id"], key, secret) for key, secret in flow["settings"].items()},
        "run": run_id, "startTime": (dag_run.start_date or datetime.now().astimezone()).isoformat(),
    }, handlers)
    if "stopped" in result:  # a placeholder or unfinished part: nothing is pushed, so no later step runs
        raise AirflowFailException(result["stopped"])
    done = result["done"]
    ti.xcom_push(key="flow", value=json.dumps(done))  # as text: Airflow reserves some keys in objects
    if not done["started"]:
        raise AirflowSkipException("the trigger conditions were not met")
    if last:
        report = done["report"]
        print("flow result:", json.dumps({"status": report["status"], "actions": report["actions"]}))
        if report["status"] != "Succeeded":
            raise AirflowException("the flow failed: an error was not handled")
        return
    record = done["actions"].get(task["name"])  # none for a Terminate that just ran
    status = record["status"] if record else "Succeeded"
    if status == "Skipped":
        raise AirflowSkipException("skipped by its run-after settings")
    if status != "Succeeded":
        raise AirflowException(f"{status}: {(record.get('error') or {}).get('message', '')[:500]}")


def build(source: str, handlers: dict) -> DAG:
    """source is the JSON the converter wrote; handlers maps placeholder action names to functions or None."""
    flow = json.loads(source)
    when = flow["schedule"]
    if when is None:
        schedule = None
    elif "cron" in when:
        schedule = CronTriggerTimetable(when["cron"], timezone=when["zone"])
    else:
        schedule = DeltaTriggerTimetable(timedelta(seconds=when["seconds"]))
    dag = DAG(flow["dag_id"], dag_display_name=flow["name"], schedule=schedule,
              start_date=datetime.fromisoformat(flow["start"]),
              end_date=datetime.fromisoformat(flow["end"]) if flow["end"] else None,
              catchup=False, is_paused_upon_creation=True, default_args={"retries": 0})
    tasks = {}
    for index, task in enumerate(flow["tasks"]):
        # partial, not op_args: Airflow would fill in {{ }} from the flow's text as a template
        tasks[task["id"]] = PythonOperator(
            task_id=task["id"], task_display_name=task["label"], dag=dag, trigger_rule=TriggerRule.ALL_DONE,
            python_callable=partial(_run, flow, handlers, index))
        for upstream in task["after"]:
            tasks[upstream] >> tasks[task["id"]]
    return dag
