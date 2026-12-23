"""Run in a process of its own, so AIRFLOW_HOME is set before Airflow is imported.

Loads a DAG folder as Airflow does, runs the named DAGs with dag.test() and prints what happened as JSON.
"""

import json
import sys

from airflow.dag_processing.dagbag import DagBag
from airflow.models.xcom import XComModel
from airflow.utils.session import create_session
from sqlalchemy import select


def main(folder: str, dag_ids: list[str], variables: str) -> None:
    bag = DagBag(folder)
    report = {"errors": bag.import_errors, "runs": {},
              "dags": {i: {"tasks": sorted(d.task_ids), "catchup": d.catchup, "end": str(d.end_date), "paused": d.is_paused_upon_creation,
                           "name": d.dag_display_name, "timetable": getattr(d.timetable, "expression", None),
                           "zone": str(getattr(d.timetable, "timezone", ""))} for i, d in bag.dags.items()}}
    for dag_id in dag_ids:
        run = bag.dags[dag_id].test(variable_file_path=variables)
        states = {t.task_id: str(t.state) for t in run.get_task_instances()}
        with create_session() as session:
            rows = session.execute(select(XComModel.task_id, XComModel.value).where(
                XComModel.dag_id == dag_id, XComModel.run_id == run.run_id, XComModel.key == "flow")).all()
        actions, values = {}, {}
        for _, value in rows:
            done = json.loads(value)
            done = json.loads(done) if isinstance(done, str) else done
            actions.update({name: record["status"] for name, record in done.get("actions", {}).items()})
            values.update({name: record["outputs"] for name, record in done.get("actions", {}).items()})
        report["runs"][dag_id] = {"state": str(run.state), "tasks": states, "actions": actions, "outputs": values}
    print("\nREPORT " + json.dumps(report))


if __name__ == "__main__":
    main(sys.argv[1], json.loads(sys.argv[2]), sys.argv[3])
