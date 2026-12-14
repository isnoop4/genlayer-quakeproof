// QuakeProof live check for GenLayer studionet: fee-aware, one transaction
// at a time, resumable, and every verdict read back from the contract.
//
//   CONTRACT=0x<deployed instance> node deploy/live-check.mjs
//
// Environment (no key is needed: the account here is a throwaway account
// created by this script and funded by the Studio faucet, sim_fundAccount):
//   CONTRACT            deployed QuakeProof instance (required)
//   EXPECTED_DEPLOYER   optional: get_owner() must equal it
//   STATE_FILE          default live-check.state.local.json (git-ignored, mode 600)
//   RESULTS_FILE        default live-check-results.json
//   RPC_MIN_INTERVAL_MS / RPC_MAX_PER_MINUTE   pacing, default 2500 ms / 24 (Studio allows about 30 a minute)
//   POLL_MS / WAIT_MINUTES                     finalization polling, default 10000 ms / 20 min per transaction
//
// The three cases come from data/seeds.json: a real USGS event read from
// the live API on 2026-12-14 (us7000u61t, M5.4, 79 km ENE of Dingxi,
// China) claimed truthfully (CONFIRMED), the same event claimed inflated
// by 20 tenths (REFUTED), and an invented event id USGS answers 404 for
// (NOT_FOUND). USGS revises magnitudes, so re-check the seed event's
// magnitude before running and update data/seeds.json if it moved by
// more than the contract's one-tenth tolerance.
//
// Resuming: each transaction's hash is written to STATE_FILE as soon as it
// is sent. Running the same command again confirms a transaction that was
// sent earlier instead of sending it again, and continues with the next
// step. The state file also holds the throwaway account's key; it is
// removed from it when the run finishes.
//
// Exit codes: 0 all checks pass · 1 a check failed · 2 bad configuration ·
// 3 the RPC answered with a rate limit (stopped, nothing retried) ·
// 4 a transaction is still pending (run again later) · 5 a send has an
// unknown outcome (read the message; nothing was re-sent).
import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import {
  ConfigError, fileStore, isAddress, openJournal, sameAddress,
  sendOnce, succeeded,
} from "./v2-helpers.mjs";

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..");
const STOP_ERRORS = new Set(["RateLimitError", "PendingError", "UnknownOutcomeError", "ConfigError"]);

export const SEEDS = JSON.parse(readFileSync(path.join(ROOT, "data", "seeds.json"), "utf-8"));
export const CASES = Object.fromEntries(SEEDS.cases.map((c) => [c.tag, c]));
export const FUNDING_GEN = 3;

const num = (v) => Number(v);
const finalizedWithMajority = (info) =>
  Boolean(info) && info.status === "FINALIZED" && info.consensus === "MAJORITY_AGREE" && succeeded(info);

export async function runLiveCheck({ chain, journal, expectedDeployer = "", log = console.log, onProgress = () => {} }) {
  const results = {
    network: "studionet", chainId: 61999, version: "quakeproof-1",
    contract: chain.contract,
    explorer: chain.explorer ? `${chain.explorer}/address/${chain.contract}` : null,
    seeds: SEEDS,
    startedAt: journal.data.startedAt, resumed: journal.resumed,
    accounts: {}, transactions: {}, checks: [],
  };

  const accounts = await journal.memo("accounts", async () => ({ caller: chain.newAccount() }));
  const caller = accounts.caller;
  results.accounts.caller = caller.address;
  await journal.memo("funded:caller", async () => {
    await chain.fund(caller.address, FUNDING_GEN);
    log(`funded caller ${caller.address} with ${FUNDING_GEN} GEN`);
    return FUNDING_GEN;
  });

  async function tx(label, fn, args, value = 0n, expectRefusal = false) {
    const info = await sendOnce(journal, chain, label,
      { key: caller.key, from: caller.address, fn, args, value, expectRefusal }, log);
    const record = { ...info, contract: chain.contract };
    results.transactions[label] = record;
    onProgress(results);
    if (!expectRefusal && !finalizedWithMajority(info)) {
      throw new Error(`${fn} ${info.tx} ended ${info.status} / ${info.consensus} / ${info.execution}`);
    }
    return record;
  }

  async function check(name, expect, fn) {
    const entry = { name, expect, contract: chain.contract };
    try {
      const out = await fn(entry);
      Object.assign(entry, out || {});
      entry.pass = Boolean(entry.pass);
    } catch (e) {
      if (e && STOP_ERRORS.has(e.name)) throw e;
      entry.pass = false;
      entry.error = String(e && e.message ? e.message : e).replace(/\s+/g, " ").slice(0, 400);
    }
    results.checks.push(entry);
    log(`${entry.pass ? "PASS" : "FAIL"}  ${entry.name}${entry.error ? " — " + entry.error : ""}`);
    onProgress(results);
    return entry;
  }

  const count = () => chain.read("get_verification_count", []);
  const recordOf = (id) => chain.readJson("get_verification", [id]);
  const claimOf = (id) => chain.readJson("get_claim", [id]);

  async function submitAndVerify(tag) {
    const seedCase = CASES[tag];
    const claimTx = await tx(`submit claim ${tag}`, "submit_claim",
      [seedCase.usgs_event_id, seedCase.claimed_mag_x10]);
    const claimId = num(await journal.memo(`claimId:${tag}`, () => chain.read("get_claim_count", [])));
    const claim = await journal.memo(`claim:${tag}`, () => claimOf(claimId));
    const before = num(await journal.memo(`count:before-${tag}`, () => count()));
    await tx(`verify ${tag}`, "verify", [claimId]);
    const after = num(await journal.memo(`count:after-${tag}`, () => count()));
    const verificationId = after;
    const record = await journal.memo(`record:${tag}`, () => recordOf(verificationId));
    const recomputed = await journal.memo(`recomputed:${tag}`, () => chain.read("recompute_verdict", [verificationId]));
    return { seedCase, claimTx, claimId, claim, before, after, verificationId, record, recomputed };
  }

  await check("submit the true claim and verify it",
    "CONFIRMED: claimed magnitude within one tenth of the USGS record; recompute_verdict() agrees", async () => {
      const out = await submitAndVerify("confirmed");
      return { ...out,
        pass: out.claim.usgs_event_id === out.seedCase.usgs_event_id
          && num(out.claim.claimed_mag_x10) === out.seedCase.claimed_mag_x10
          && out.record.verdict === "CONFIRMED" && out.record.status === 200
          && out.record.outcome === "FOUND"
          && Math.abs(out.record.observed_mag_x10 - out.seedCase.claimed_mag_x10) <= 1
          && out.record.diff_x10 <= 1
          && typeof out.record.place === "string" && out.record.place.length > 0
          && out.record.time_ms > 0 && out.recomputed === "CONFIRMED" };
    });

  await check("verify the inflated claim",
    "REFUTED: same event claimed 20 tenths above the USGS record; recompute_verdict() agrees", async () => {
      const out = await submitAndVerify("refuted");
      return { ...out,
        pass: out.record.verdict === "REFUTED" && out.record.status === 200
          && out.record.outcome === "FOUND" && out.record.diff_x10 > 1
          && out.recomputed === "REFUTED" };
    });

  await check("verify the invented event id",
    "NOT_FOUND: USGS answers 404 for the fake id; recompute_verdict() agrees", async () => {
      const out = await submitAndVerify("not_found");
      return { ...out,
        pass: out.record.verdict === "NOT_FOUND" && out.record.status === 404
          && out.record.outcome === "NOT_FOUND"
          && out.record.observed_mag_x10 === -1000
          && out.recomputed === "NOT_FOUND" };
    });

  await check("read back all three verification records",
    "list_verifications() returns NOT_FOUND, REFUTED and CONFIRMED, newest first", async () => {
      const list = await journal.memo("list", () => chain.readJson("list_verifications", [10]));
      const newest = list.slice(0, 3);
      const verdicts = newest.map((r) => r.verdict);
      const owner = await journal.memo("owner", () => chain.read("get_owner", []));
      const ownerOk = !expectedDeployer || sameAddress(owner, expectedDeployer);
      return { list, owner,
        pass: ownerOk && list.length >= 3 && verdicts[0] === "NOT_FOUND"
          && verdicts[1] === "REFUTED" && verdicts[2] === "CONFIRMED" };
    });

  results.passed = results.checks.filter((c) => c.pass).length;
  results.failed = results.checks.length - results.passed;
  results.finishedAt = new Date().toISOString();
  return results;
}

// Removes what is only needed to resume (the throwaway key).
export function scrubJournal(journal) {
  const memo = journal.data.memo;
  if (memo.accounts && memo.accounts.caller) delete memo.accounts.caller.key;
  journal.data.finishedAt = new Date().toISOString();
  journal.save();
}

// --------------------------------------------------------------------- CLI
async function main() {
  const env = process.env;
  const contractAddress = (env.CONTRACT || "").trim();
  const expectedDeployer = (env.EXPECTED_DEPLOYER || "").trim();
  if (!isAddress(contractAddress)) throw new ConfigError("CONTRACT env must be the 0x address of the deployed QuakeProof instance");
  if (expectedDeployer && !isAddress(expectedDeployer)) throw new ConfigError("EXPECTED_DEPLOYER must be a 0x address");
  const stateFile = path.resolve(ROOT, env.STATE_FILE || "live-check.state.local.json");
  if (!/\.local\.json$/.test(stateFile)) throw new ConfigError("STATE_FILE must end in .local.json (git-ignored): it holds a throwaway key while a run is open");
  const resultsFile = path.resolve(ROOT, env.RESULTS_FILE || "live-check-results.json");

  const journal = openJournal(fileStore(stateFile), { contract: contractAddress.toLowerCase() });
  if (journal.data.finishedAt) {
    console.log(`This run already finished at ${journal.data.finishedAt} (${path.basename(stateFile)}). Move that file away to start a new run.`);
    return 0;
  }
  const { createStudioChain } = await import("./studio-chain.mjs");
  const chain = createStudioChain({ contract: contractAddress });
  const guard = chain.guard;
  const writeResults = (r) => writeFileSync(resultsFile, JSON.stringify(r, (_k, v) => (typeof v === "bigint" ? v.toString() : v), 2) + "\n");
  let latest = null;
  console.log(`QuakeProof live check · ${contractAddress}${journal.resumed ? " · RESUMING from " + path.basename(stateFile) : ""}`);
  try {
    const results = await runLiveCheck({ chain, journal, expectedDeployer, onProgress: (r) => { latest = r; } });
    results.rpcRequests = guard.total;
    writeResults(results);
    // The throwaway key is removed once every check passed. After a failed
    // run the state stays as it is, so the same command can be run again
    // (finished transactions are never re-sent); delete the state file by
    // hand when the failure has been looked at.
    if (results.failed === 0) scrubJournal(journal);
    else console.log(`State kept in ${path.basename(stateFile)} (mode 600, git-ignored; holds a throwaway key only).`);
    console.log(`\n${results.passed} of ${results.checks.length} checks pass · ${Object.keys(results.transactions).length} transactions · ${guard.total} RPC requests in this process`);
    console.log(`Wrote ${path.basename(resultsFile)}`);
    return results.failed === 0 ? 0 : 1;
  } catch (e) {
    if (latest) writeResults({ ...latest, finishedAt: null, stopped: { reason: e.name, message: e.message, at: new Date().toISOString() }, rpcRequests: guard.total });
    throw e;
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().then((code) => process.exit(code), (e) => {
    const stop = e && STOP_ERRORS.has(e.name);
    console.error(`\n${stop ? "STOPPED" : "ERROR"}: ${e && e.message ? e.message : e}`);
    if (stop && e.name !== "ConfigError") console.error("The run state is saved. Nothing is retried automatically.");
    process.exit(stop ? e.exitCode : 1);
  });
}
