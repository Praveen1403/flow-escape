# Flow Escape

[![Tests](https://github.com/Praveen1403/flow-escape/actions/workflows/test.yml/badge.svg)](https://github.com/Praveen1403/flow-escape/actions/workflows/test.yml)

**Convert Power Automate cloud flows to Node-RED or Airflow, with a worklist of every step that still needs a person.**

Moving off Power Automate usually means rebuilding every cloud flow by hand. Flow Escape converts the flows in an exported solution to Node-RED (or, for scheduled flows, Airflow) and writes a worklist of everything that still needs a person, so no step is dropped silently.

It works offline on files: no Microsoft login, API or SDK.

## Before you run a converted flow

**A converted flow is live. Once deployed, its Http actions call real addresses and its schedule fires.**

- Read `worklist.md` and the converted flow first. Flows from someone else are untrusted.
- `make nodered` loads one flow that you name, never all of them.
- A scheduled flow in Node-RED starts its schedule as soon as it is deployed.
- Turning on (unpausing) an Airflow DAG runs it once at once, for the latest scheduled time that has passed.
- Connector actions are placeholders. They stop with an error until you write them.

## Example

`PatchTuesdayArbitraryDateFlow` from the public `patch-tuesday` sample takes a date and answers with that month's Patch Tuesday.

**The original flow has a bug, and the converted flow keeps it on purpose.** For a month that starts on a Sunday it answers with the 1st: `2026-02-10` gives `2026-02-01`, not `2026-02-10`. Its list of days to add holds 0 for a Sunday where it needs 9. A converter must not repair a flow silently, so check the logic of your own flows too.

One of its actions, as Power Automate exports it (metadata left out):

```json
"Compose_-_Patch_Tuesday": {
  "runAfter": { "Initialize_variable_-_DaysToAdd": ["Succeeded"] },
  "type": "Compose",
  "inputs": "@addDays(outputs('Compose_-_Start_of_Month'),variables('DaysToAdd'))"
}
```

The same action in Node-RED is a Function node, wired after the node before it. This is its code:

```js
const action = {
  "name": "Compose_-_Patch_Tuesday",
  "type": "Compose",
  "in": null,
  "runAfter": {
    "Initialize_variable_-_DaysToAdd": [
      "Succeeded"
    ]
  },
  "inputs": "@addDays(outputs('Compose_-_Start_of_Month'),variables('DaysToAdd'))"
};
return global.get('flowescape').run(node, msg, action);
```

All 7 actions converted, and the worklist still has two things to do:

```
## PatchTuesdayArbitraryDateFlow-9F5C360E-9184-EE11-8179-000D3A5A8269
7 actions, 0 need work.

- [ ] Whole flow: trigger manual: anyone who can reach /start/PatchTuesdayArbitraryDateFlow-... can start this flow. Power Automate protected it. Turn on httpNodeAuth in settings.js before opening it to a network
- [ ] Whole flow: trigger manual: was started by PowerAppV2. Make that caller use the new address
```

(Shortened.) A flow that uses connectors also gets lines like this one, from the `gym-management-app` sample:

```
- [ ] **Get\_items\_3\_days**: connector shared\_sharepointonline needs its own login. Write the call, or wire in another node
```

## Requirements

- [uv](https://docs.astral.sh/uv/getting-started/installation/)
- [Node.js](https://nodejs.org/) 22 with npm
- `make`, `curl` and `shasum`

| System | Status |
|---|---|
| macOS | Developed and tested here |
| Linux | The tests run on every push, except those that need the sample flows or Airflow |
| Windows | Not tested. Use [WSL 2](https://learn.microsoft.com/windows/wsl/install) and clone the project into its own file system, not under `/mnt/c` |

## Quick start

Run every command from the project folder.

```sh
uv sync
npm ci --ignore-scripts
```

`npm ci` reports known vulnerabilities in packages that come with Node-RED 5.0.12 (34 on 2026-12-22, run `npm audit` to see them). Do not run `npm audit fix --force`: it replaces Node-RED with a much older version.

### Get one sample

The samples are not part of this repository. They come from [pnp/powerplatform-samples](https://github.com/pnp/powerplatform-samples) (MIT) at commit `fce58178ed5a99e80c47e5cc9c98062e2fc9e963`. Some samples hold sensitive-looking values, so keep them on your machine: `samples/pnp/` is in `.gitignore`.

[scripts/samples.sha256](scripts/samples.sha256) lists a checksum, a local name and the source path for each of the 46 flows. Paste this to define the download command:

```sh
get_samples() {
  base=https://raw.githubusercontent.com/pnp/powerplatform-samples/fce58178ed5a99e80c47e5cc9c98062e2fc9e963/samples
  while read -r sum file from; do
    curl -sSfL --create-dirs -o "samples/pnp/$file" "$base/$from" &&
      (cd samples/pnp && echo "$sum  $file" | shasum -a 256 -c -)
  done
}
```

Then get the three flows of one sample. Each of the three lines must end in `OK`:

```sh
grep ' patch-tuesday/' scripts/samples.sha256 | get_samples
```

### Node-RED

```sh
uv run flowescape convert samples/pnp/patch-tuesday --to nodered
```

It prints `Actions: 15, converted 15, on the worklist 0`. Read `converted/nodered/worklist.md`. Then run one flow:

```sh
make nodered FLOW=ArbitraryDate
```

`FLOW` is the file name, or a part of it that only one file has. Leave Node-RED running (the editor is at `http://127.0.0.1:1880`) and, in a second terminal, call the flow:

```sh
curl -X POST http://127.0.0.1:1880/start/PatchTuesdayArbitraryDateFlow-9F5C360E-9184-EE11-8179-000D3A5A8269 \
  -H 'Content-Type: application/json' -d '{"text":"2026-12-22"}'
```

The answer is `{"patchtuesday":"2026-12-08T00:00:00.0000000"}`. Stop Node-RED with Ctrl+C.

- Port 1880 in use? Run `PORT=1881 make nodered FLOW=...` and use that port.
- Your edits are kept in `.nodered/<name>.json`. Delete that file to load a freshly converted flow.
- `converted/<target>/` holds one conversion at a time. Files of an earlier one, and files you edited there, are renamed to `.bak`, `.bak2` and so on, never deleted. A folder you choose with `--out` is not tidied, only files with the same name are kept as `.bak`.

### Airflow (scheduled flows only)

One flow of this sample runs on a schedule. This installs Airflow 3.4.1 into `.venv` and converts it:

```sh
make airflow
uv run flowescape convert samples/pnp/patch-tuesday --to airflow
```

It reports `Flows converted: 1 of 3` and `on the worklist 12`: the other two flows do not start on a schedule, so all their 12 actions are listed there. Run the one DAG once, without turning its schedule on:

```sh
export AIRFLOW_HOME="$PWD/.airflow/home" AIRFLOW__CORE__DAGS_FOLDER="$PWD/converted/airflow" AIRFLOW__CORE__LOAD_EXAMPLES=False
uv run airflow db migrate
uv run airflow dags test IsitPatchTuesday-1E7C5C7B-0884-EE11-8179-000D3A5A8520
```

In the log, find the line that starts with `flow result:`. It shows `"status": "Succeeded"`, and which of `Compose` (it is Patch Tuesday) or `Compose_2` (it is not) ran. To run it on its schedule, copy the contents of `converted/airflow/` to your Airflow's DAG folder; the workers need Node.js 22.

### Your own flows

Export the solution as a `.zip` and give its path instead of the sample folder. `uv run flowescape inventory <solution.zip>` counts its flows and actions first. Treat the output as private: it holds names, addresses and values from your flows. If a flow cannot be read or converted, the others go on, `worklist.md` names it and the command returns 1.

Secrets and parameter defaults that are recognised become empty settings for you to fill in. **Recognition misses some, so read the output before you share it** (see [Limits](#limits)). A text that equals a parameter default gets a setting of its own (`FLOW_value_1`), and the worklist says where it was. Give it the original text: the parameter itself may have another value. A setting you leave empty stops the flow, unless the original could be empty.

## Coverage

Measured on all 46 flows of the samples at the commit above. To repeat it, download them all first (`get_samples < scripts/samples.sha256`, 46 lines of `OK`).

**Converted** means the action's definition is in the output and our engine can run it. It does not mean the flow is ready: it may still need its trigger pointed somewhere, a schedule checked or settings filled in.

| What | Result | Command |
|---|---|---|
| Flows and actions | 46 flows, 510 actions: 380 built-in (17 types), 128 connector, 2 child flow calls | `uv run flowescape inventory samples/pnp` |
| Node-RED | 46 of 46 flows written; 368 actions converted, 142 need a person | `uv run flowescape convert samples/pnp --to nodered` |
| Why those 142 | 128 connectors, 2 child flow calls, 12 use `xml` or `xpath` | the reasons in `converted/nodered/worklist.md` |
| Airflow | 4 of 46 flows start on a schedule and get a DAG; of their 89 actions, 74 converted and 15 need a person | `uv run flowescape convert samples/pnp --to airflow` |
| Expressions | 839 of 852 run on made-up data; 12 use unsupported functions, 1 is `div(5, 0)`, which fails on purpose | `node scripts/expression-coverage.js` |
| Behaviour | 10 sample flows in Node-RED, with fake replies, give the expected results | `uv run python -m unittest -v tests.test_behaviour` (files in `tests/expected/`) |
| Load and start | all 46 load in Node-RED; started with an empty body and nothing filled in, 5 succeed, 30 fail and 11 do not start | `make test` |

The command for the Airflow row reports 436 "on the worklist": that counts every action of the 42 flows that get no DAG. Of the 4 scheduled flows, all load in Airflow and one is tested from start to finish (`make airflow`, then `make test`).

How to read these numbers:

- The results **match documented behaviour** as far as they are tested. Nothing was compared with the real Power Automate service.
- The behaviour tests are not independent. Their author had read the engine before writing the expected results.
- "Runs" for an expression means it evaluates without an error on made-up data, not that the value was checked.
- 46 public samples do not represent every company.

`make test` also works with only some samples, or none: tests that need all 46 are skipped and say so. The tests that run Airflow are skipped until you run `make airflow`.

## How it works

```
solution.zip -> reader -> flow steps -> converter -+-> flow.json (Node-RED) or dag.py (Airflow)
                                                   +-> worklist.md
```

- `flowescape/reader.py` reads the zip in memory and limits the unpacked size.
- `flowescape/to_nodered.py` makes one Function node per action, wired in run-after order.
- `flowescape/to_airflow.py` makes one task per top-level action. Conditions and loops run inside their task.
- `runtime/engine.js` applies the run-after, scope, loop and Terminate rules for both targets.
- `runtime/expressions.js` parses and evaluates expressions. It never uses `eval`.
- `flowescape/redact.py` turns secrets and parameter defaults into named settings.

In your own Node-RED, copy the `functionGlobalContext` part of `runtime/settings.js` into its settings before you import a converted flow.

## Limits

- Connectors (SharePoint, Teams, Outlook and others) are placeholders with their inputs kept. Child flow calls are left to you.
- Only these 17 action types are converted: Compose, SetVariable, InitializeVariable, If, Foreach, Response, Query, Scope, ParseJson, Select, Switch, AppendToArrayVariable, AppendToStringVariable, Terminate, Wait, Http and IncrementVariable. Not supported, among others: Do until, Join, Create CSV table, Create HTML table, Decrement variable, and Http with a certificate or managed identity. Each one is listed and stops the flow.
- 107 of the 137 functions in [Microsoft's reference](https://learn.microsoft.com/azure/logic-apps/expression-functions-reference) are supported. `node -p "require('./runtime/expressions.js').supported.join('\n')"` lists them. The other 30, such as `xml`, `xpath`, `formatNumber`, `sort`, `ticks` and `nthIndexOf`, are listed and stop the flow. `intersection` takes arrays only.
- Settings of an action or trigger that we do not apply are on the worklist. If one could change the result (static results, pagination, schema validation, a relative path, any we do not know), the flow stops there. Limits on how many runs may overlap are listed but not applied.
- Dates in languages other than `en-US`: a date format with `/`, `:`, AM/PM or short names, and some month names, stops the flow, because .NET writes those in the way of each culture. So does a time zone that is not in `runtime/datetime.js`, and a delay above 24 days.
- Whole numbers above 9007199254740991 (2^53 - 1) stop the flow, because JavaScript would round them.
- `result()` of a loop follows the example in Microsoft's reference, except that `status` and the times stand beside each round's outputs, as they do for a scope.
- Loops run one item at a time, in order, even where Power Automate ran them in parallel.
- A run is lost if Node-RED restarts.
- Some schedules are approximated or cannot be expressed. The worklist says which.
- In Airflow, settings are Variables, and an action output that holds a setting's value is kept in Airflow's database (XCom). Airflow hides secret settings in the logs of a worker, but `airflow dags test` prints what your own handler prints as it is.
- A 202 answer to an Http action is not followed up.
- Finding secrets is guesswork. What gets past it, for example:
  - a password in ordinary prose, in a language other than English, or in a field whose name does not give it away;
  - a parameter default shorter than 6 characters, or a plain word in another letter case;
  - a secret put together from pieces, or encoded in a way other than URL encoding or base64;
  - names: flow, file, action, trigger and case names are written as they are. The worklist warns if one holds a parameter default.
- It also finds too much at times. Such a text becomes a setting that you fill in with the original.
- No approvals, desktop flows, Copilot flows or canvas apps, and no way back to Power Automate.
- `npm audit` lists open advisories in packages that Node-RED 5.0.12 uses, mostly its HTML parser (checked 2026-12-23). Its only full fix is a downgrade to Node-RED 1.3.7. Run `make nodered` on your own machine, not on a public server.

## License and credits

MIT, see [LICENSE](LICENSE).

- Sample flows, and the names and values taken from them in `tests/expected/` and this file: [pnp/powerplatform-samples](https://github.com/pnp/powerplatform-samples), MIT, Copyright (c) 2021 Microsoft 365 Community.
- Examples in `tests/expressions.test.js`: [MicrosoftDocs/azure-docs](https://github.com/MicrosoftDocs/azure-docs), CC BY 4.0.
- [Node-RED](https://nodered.org/) 5.0.12 and [Apache Airflow](https://airflow.apache.org/) 3.4.1, both Apache-2.0.

Not affiliated with Microsoft.
