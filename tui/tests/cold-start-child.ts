import {
  registerTuiWindow,
  unregisterTuiWindow,
} from "../packages/hku-client/src/entry/cold-start";

const database = process.argv[2]!;
const enabled = process.argv[3] === "cold";
const hold = process.argv[4] === "hold";

const state = await registerTuiWindow(database, enabled);
process.stdout.write(`STATE:${JSON.stringify(state)}\n`);

if (hold) {
  await new Promise<void>((resolve) => {
    process.stdin.resume();
    process.stdin.once("end", () => resolve());
  });
}

const result = await unregisterTuiWindow(database);
process.stdout.write(`UNREG:${JSON.stringify(result)}\n`);
