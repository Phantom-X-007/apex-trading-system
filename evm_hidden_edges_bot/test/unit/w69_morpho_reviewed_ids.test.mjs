// W69 Morpho reviewed public ids: the committed evm_hidden_edges_bot/targets/reviewed_public_ids.json is exactly what
// generate_morpho_targets.mjs writes. Offline: the generator's per-chain result is rebuilt from the committed files (no
// RPC), rendered again with renderOutputs, and every output must match the committed bytes, the reviewed list included.
// The provenance holds bare hex only, so the list covers the markets file and the owner book (apex/security_audit.py
// REVIEWED_PUBLIC_ID_LISTS; the audit side is tests/test_w69_morpho_public_id_files.py).
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";
import { describe, it } from "node:test";

import {
  MORPHO_CHAINS, OWNER_BOOK_FILE, PROVENANCE_FILE, REVIEWED_IDS_FILE, REVIEWED_IDS_SCHEMA, marketsFileName, renderOutputs,
  repoPathOf, reviewedPublicIds,
} from "../../targets/generate_morpho_targets.mjs";
import { stableJson } from "../../../stablecoin_depeg_bot/targets/target_gen_common.mjs";

const DIR = path.resolve(path.dirname(fileURLToPath(import.meta.url)), "..", "..", "targets");
const read = (name) => fs.readFileSync(path.join(DIR, name), "utf8");
const committedJson = () => fs.readdirSync(DIR).filter((n) => n.endsWith(".json")).sort();
const KEY = "ab".repeat(32); // synthetic 32-byte value shaped like a key (never a real one)

/** The per-chain generator result the committed files were rendered from (renderOutputs' input), rebuilt offline. */
function perChainFromCommitted() {
  const prov = JSON.parse(read(PROVENANCE_FILE));
  const book = JSON.parse(read(OWNER_BOOK_FILE));
  const order = [...new Set(prov.addresses.map((a) => a.chainId))];
  assert.deepEqual([...order].sort((a, b) => a - b), Object.keys(prov.chains).map(Number).sort((a, b) => a - b));
  return order.map((chainId) => {
    const { chainName, blockNumber, verifiedOn, morphoBlue, file, rows: nRows, ...stats } = prov.chains[chainId];
    const chain = MORPHO_CHAINS[chainId];
    assert.equal(chain.name, chainName);
    assert.equal(chain.blue, morphoBlue);
    const rows = file ? JSON.parse(read(file)).targets : [];
    assert.equal(rows.length, nRows);
    const ownerBook = book.chains[chainId]
      ? { chains: { [chainId]: book.chains[chainId] }, morphoMarkets: Object.fromEntries(Object.entries(book.morphoMarkets).filter(([, m]) => m.chainId === chainId)) }
      : null;
    return {
      chainId, chain, blockNumber, verifiedOn, rows, ownerBook, stats,
      addresses: prov.addresses.filter((a) => a.chainId === chainId), excluded: prov.excluded.filter((e) => e.chainId === chainId),
    };
  });
}

describe("reviewed_public_ids.json is the generator's output", () => {
  it("renderOutputs over the committed per-chain result reproduces every committed file byte for byte, the list included", () => {
    const out = renderOutputs(perChainFromCommitted());
    assert.deepEqual(out.map((f) => f.name).sort(), committedJson());
    for (const f of out) assert.equal(f.text, read(f.name), f.name);
    assert.ok(out.some((f) => f.name === REVIEWED_IDS_FILE));
  });

  it("the committed list is reviewedPublicIds of the committed target files", () => {
    const files = committedJson().filter((n) => n !== REVIEWED_IDS_FILE).map((name) => ({ name, text: read(name) }));
    assert.equal(stableJson(reviewedPublicIds(files)), read(REVIEWED_IDS_FILE));
  });

  it("covers exactly the markets file and the owner book, each with its 0x market ids; the provenance holds none", () => {
    const list = JSON.parse(read(REVIEWED_IDS_FILE));
    assert.deepEqual(Object.keys(list), ["schema", "generator", "files"]);
    assert.equal(list.schema, REVIEWED_IDS_SCHEMA);
    assert.equal(list.generator, "evm_hidden_edges_bot/targets/generate_morpho_targets.mjs");
    assert.deepEqual(Object.keys(list.files), [repoPathOf(marketsFileName(1)), repoPathOf(OWNER_BOOK_FILE)]);
    const marketIds = JSON.parse(read(marketsFileName(1))).targets.map((r) => r.marketId).sort();
    assert.equal(marketIds.length, 12);
    for (const ids of Object.values(list.files)) assert.deepEqual(ids, marketIds);
    assert.doesNotMatch(read(PROVENANCE_FILE), /0x[0-9a-f]{64}/i, "provenance bytes32 are bare hex");
  });
});

describe("reviewedPublicIds fails closed", () => {
  const markets = (extra = "") => ({ name: marketsFileName(1), text: `{"targets":[{"marketId":"0x${"cd".repeat(32)}"}]${extra}}\n` });
  it("refuses a 0x id in the provenance (it must stay bare hex and uncovered)", () => {
    assert.throws(() => reviewedPublicIds([markets(), { name: PROVENANCE_FILE, text: `{"m":"0x${KEY}"}` }]), /bare hex/);
  });
  it("refuses a covered file with a bare, 0X, uppercase or overlong hex run next to its ids", () => {
    for (const v of [KEY, `0X${KEY}`, `0x${KEY}ab`, `0x${"CD".repeat(32)}`]) {
      assert.throws(() => reviewedPublicIds([markets(`,"x":"${v}"`)]), /hex run|lowercase/, v);
    }
  });
  it("refuses output with no 0x id at all, and lists ids sorted, unique and lowercase", () => {
    assert.throws(() => reviewedPublicIds([{ name: OWNER_BOOK_FILE, text: "{}" }]), /nothing to list/);
    const twice = { name: marketsFileName(1), text: `["0x${"ef".repeat(32)}","0x${"cd".repeat(32)}","0x${"ef".repeat(32)}"]` };
    assert.deepEqual(reviewedPublicIds([twice]).files[repoPathOf(marketsFileName(1))], [`0x${"cd".repeat(32)}`, `0x${"ef".repeat(32)}`]);
  });
});
