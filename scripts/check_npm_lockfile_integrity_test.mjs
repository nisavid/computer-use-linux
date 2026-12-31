import assert from "node:assert/strict";
import { execFile, execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import { mkdtempSync, mkdirSync, readFileSync, rmSync, writeFileSync } from "node:fs";
import { createServer } from "node:http";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import { promisify } from "node:util";
import { checkLockfileIntegrity } from "./check_npm_lockfile_integrity.mjs";

const integrity = (bytes) => `sha512-${createHash("sha512").update(bytes).digest("base64")}`;
const validDigest = integrity("original package");
const lockWith = (entry) => ({ lockfileVersion: 3, packages: { "node_modules/alias/node_modules/child": entry } });

test("checks every remote entry, including nested aliases and optional dependencies", () => {
	for (const resolved of ["https://registry.example/child.tgz", "HTTP://registry.example/child.tgz", undefined]) {
		for (const invalid of [undefined, "", "sha512-invalid", `sha512-${"A".repeat(85)}B==`, "sha1-abc"]) {
			assert.throws(() => checkLockfileIntegrity(lockWith({ resolved, integrity: invalid, optional: true })), /SHA-512/);
		}
		if (resolved === undefined) {
			assert.throws(() => checkLockfileIntegrity(lockWith({ resolved, integrity: validDigest })), /resolved URL/);
		} else {
			assert.doesNotThrow(() => checkLockfileIntegrity(lockWith({ resolved, integrity: validDigest })));
		}
	}
	for (const resolved of ["", " ", "git+https://registry.example/repo.git"]) {
		assert.throws(() => checkLockfileIntegrity(lockWith({ resolved, integrity: validDigest })), /resolved URL/);
	}
	assert.throws(() => checkLockfileIntegrity(lockWith({ integrity: validDigest, inBundle: true })), /resolved URL/);
	assert.doesNotThrow(() => checkLockfileIntegrity(lockWith({ resolved: "file:../workspace", link: true })));
	assert.doesNotThrow(() => checkLockfileIntegrity(lockWith({ resolved: "file:../local.tgz" })));
	assert.doesNotThrow(() => checkLockfileIntegrity({ lockfileVersion: 3, packages: { "": { name: "root" } } }));
	assert.throws(() => checkLockfileIntegrity({ lockfileVersion: 1 }), /version 3/);
});

test("rejects shrinkwrap reloads even when the outer lock is integrity-complete", () => {
	for (const flag of ["hasShrinkwrap", "_hasShrinkwrap"]) {
		assert.throws(() => checkLockfileIntegrity(lockWith({
			resolved: "https://registry.example/parent.tgz", integrity: validDigest, [flag]: true,
		})), /hasShrinkwrap/);
	}
});

const tarballUrl = (name, version) => `https://registry.example/${name}/-/${name.split("/").pop()}-${version}.tgz`;
const locked = (copies) => ({ lockfileVersion: 3, packages: Object.fromEntries(Object.entries(copies).map(
	([path, version]) => [path,
		{ version, resolved: tarballUrl(path.split("node_modules/").pop(), version), integrity: validDigest }])) });
const nested = "node_modules/parent/node_modules/ws";

test("rejects a nested copy that is not at its override's version", () => {
	const lock = locked({ "node_modules/ws": "8.23.4", [nested]: "8.21.0" });
	assert.throws(() => checkLockfileIntegrity(lock, { ws: "8.23.4" }),
		{ message: `${nested}: version 8.21.0 does not match override 8.23.4` });
	lock.packages["node_modules/alias"] = { ...lock.packages[nested], name: "ws" };
	assert.throws(() => checkLockfileIntegrity(lock, { ws: "8.23.4" }), /node_modules\/alias: version 8\.21\.0/);
});

test("applies an override to a copy's folder name and to its real name", () => {
	for (const [key, path] of [["my-ws", "node_modules/my-ws"], ["ws", "node_modules/ws"]]) {
		const lock = locked({ [path]: "8.21.0" });
		lock.packages[path].name = "other";
		lock.packages[path].resolved = tarballUrl("other", "8.21.0");
		assert.throws(() => checkLockfileIntegrity(lock, { [key]: "8.23.4" }),
			{ message: `${path}: version 8.21.0 does not match override 8.23.4` });
	}
});

test("rejects an overridden registry entry whose tarball is not the locked version's", () => {
	for (const [path, name, real] of [["node_modules/ws", undefined, "ws"],
		["node_modules/@scope/ws", undefined, "@scope/ws"], ["node_modules/my-ws", "ws", "ws"],
		["node_modules/ws", "@scope/other", "@scope/other"]]) {
		const key = path.slice("node_modules/".length);
		const lock = locked({ [path]: "8.23.4" });
		Object.assign(lock.packages[path], { name, resolved: tarballUrl(real, "8.23.4") });
		assert.doesNotThrow(() => checkLockfileIntegrity(lock, { [key]: "8.23.4" }));
		const tarball = `${real.split("/").pop()}-8.23.4.tgz`;
		for (const resolved of [tarballUrl(real, "8.21.0"), tarballUrl(`not-${real.split("/").pop()}`, "8.23.4"),
			`${tarballUrl(real, "8.21.0")}?x=1`, `${tarballUrl(real, "8.21.0")}#/-/${tarball}`]) {
			lock.packages[path].resolved = resolved;
			assert.throws(() => checkLockfileIntegrity(lock, { [key]: "8.23.4" }),
				{ message: `${path}: resolved URL of an overridden package must name ${tarball}` });
		}
	}
});

test("reads a tarball name only from the registry's URL layout, without query or fragment", () => {
	const lock = locked({ "node_modules/ws": "8.23.4" });
	for (const resolved of ["https://registry.example/download/@o/p/1.0.0/0123abcd",
		"https://registry.example/ws-8.23.4.tgz?x=1", "https://registry.example/dl/other-0.9.0.tgz",
		`${tarballUrl("ws", "8.23.4")}?x=1`,
		`${tarballUrl("ws", "8.23.4")}#sha`]) {
		lock.packages["node_modules/ws"].resolved = resolved;
		assert.doesNotThrow(() => checkLockfileIntegrity(lock, { ws: "8.23.4" }), resolved);
	}
});

test("checks the version of local and linked copies", () => {
	for (const entry of [{ version: "8.21.0", resolved: "file:ws-8.21.0.tgz" },
		{ version: "8.21.0", resolved: "../ws", link: true }]) {
		assert.throws(() => checkLockfileIntegrity(lockWith(entry), { child: "8.23.4" }),
			/version 8\.21\.0 does not match override 8\.23\.4/);
	}
	assert.throws(() => checkLockfileIntegrity(
		{ lockfileVersion: 3, packages: { "node_modules/ws": { version: "8.21.0", resolved: "file:ws-8.21.0.tgz" } } },
		{ ws: "8.23.4" }), { message: "node_modules/ws: version 8.21.0 does not match override 8.23.4" });
});

test("accepts copies that all match their override", () => {
	const lock = locked({ "node_modules/ws": "8.23.4", [nested]: "8.23.4",
		"node_modules/@scope/ws": "1.0.0", "node_modules/ws-other": "1.0.0" });
	assert.doesNotThrow(() => checkLockfileIntegrity(lock, { ws: "8.23.4", absent: "1.0.0-rc.1+build.2" }));
});

test("refuses an override that is not one exact version", () => {
	for (const [name, value] of [["ws", "^8.23.4"], ["ws", "8.x"], ["ws", "8.23"], ["ws", ">=8.23.4"],
		["ws", "8.23.4 || 9.0.0"], ["ws", "latest"], ["ws", "$ws"], ["ws", "npm:other@8.23.4"],
		["ws", "https://registry.example/ws.tgz"], ["ws", { ".": "8.23.4" }], ["ws@7", "8.23.4"],
		["@scope/ws@7", "8.23.4"]]) {
		assert.throws(() => checkLockfileIntegrity(locked({}), { [name]: value }),
			{ message: `override ${name}: ${JSON.stringify(value)} is not one exact version of one package name, so it cannot be checked` });
	}
	for (const overrides of [null, "ws", ["ws"]]) {
		assert.throws(() => checkLockfileIntegrity(locked({}), overrides), /overrides must be an object/);
	}
});

test("command line reads the overrides in the package.json beside the lock", (t) => {
	const dir = mkdtempSync(join(tmpdir(), "npm-lock-overrides-"));
	t.after(() => rmSync(dir, { recursive: true, force: true }));
	writeFileSync(join(dir, "package.json"), JSON.stringify({ overrides: { ws: "8.23.4" } }));
	writeFileSync(join(dir, "package-lock.json"), JSON.stringify(locked({ [nested]: "8.21.0" })));
	assert.throws(() => execFileSync(process.execPath, [
		fileURLToPath(new URL("./check_npm_lockfile_integrity.mjs", import.meta.url)), join(dir, "package-lock.json"),
	], { stdio: "pipe" }), (error) => error.stderr.includes(`${nested}: version 8.21.0 does not match override 8.23.4`));
});

test("checked-in Pi lock satisfies the pre-install policy", () => {
	const read = (name) => JSON.parse(readFileSync(new URL(`../pi/${name}`, import.meta.url), "utf8"));
	checkLockfileIntegrity(read("package-lock.json"), read("package.json").overrides);
});

test("npm ci enforces outer integrity despite an incomplete published shrinkwrap", { timeout: 30_000 }, async (t) => {
	const dir = mkdtempSync(join(tmpdir(), "npm-lock-integrity-"));
	const tarballs = new Map();
	const server = createServer((request, response) => {
		const bytes = tarballs.get(request.url);
		response.writeHead(bytes ? 200 : 404, { "Content-Type": "application/octet-stream" });
		response.end(bytes);
	});
	t.after(async () => {
		await new Promise((resolve) => server.close(resolve));
		rmSync(dir, { recursive: true, force: true });
	});
	await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
	const base = `http://127.0.0.1:${server.address().port}`;
	/**
	 * Pack a local fixture without contacting a registry or running package scripts.
	 * @param {string} name Unique fixture directory and tarball name.
	 * @param {Record<string, string | object>} files Package-relative fixture contents.
	 * @returns {Buffer} Compressed tarball bytes for the local HTTP server.
	 */
	function pack(name, files) {
		const root = join(dir, name);
		mkdirSync(join(root, "package"), { recursive: true });
		for (const [path, content] of Object.entries(files)) {
			writeFileSync(join(root, "package", path), typeof content === "string" ? content : JSON.stringify(content));
		}
		const output = join(dir, `${name}.tgz`);
		execFileSync("tar", ["-czf", output, "-C", root, "package"]);
		return readFileSync(output);
	}
	const child = pack("child", { "package.json": { name: "child", version: "1.0.0" }, "index.js": 'module.exports = "original";\n' });
	const changedChild = pack("changed-child", { "package.json": { name: "child", version: "1.0.0" }, "index.js": 'module.exports = "substituted";\n' });
	const childEntry = { version: "1.0.0", resolved: `${base}/child.tgz` };
	const parentManifest = { name: "parent", version: "1.0.0", dependencies: { child: "1.0.0" } };
	const parent = pack("parent", {
		"package.json": parentManifest,
		"npm-shrinkwrap.json": { name: "parent", version: "1.0.0", lockfileVersion: 3,
			packages: { "": parentManifest, "node_modules/child": childEntry } },
	});
	tarballs.set("/parent.tgz", parent);
	const manifest = { name: "fixture", version: "1.0.0", dependencies: { parent: "1.0.0" } };
	const lock = { name: "fixture", version: "1.0.0", lockfileVersion: 3, packages: {
		"": manifest,
		// Deliberately omit hasShrinkwrap, as in the corrected Pi lock.
		"node_modules/parent": { ...parentManifest, resolved: `${base}/parent.tgz`, integrity: integrity(parent) },
		"node_modules/parent/node_modules/child": { ...childEntry, integrity: integrity(child) },
	} };
	checkLockfileIntegrity(lock);
	for (const [name, bytes] of [["original", child], ["substituted", changedChild], ["registry-substitution", changedChild]]) {
		tarballs.set("/child.tgz", bytes);
		const candidate = structuredClone(lock);
		if (name === "registry-substitution") {
			delete candidate.packages["node_modules/parent/node_modules/child"].resolved;
			assert.throws(() => checkLockfileIntegrity(candidate), /resolved URL/);
			continue;
		}
		checkLockfileIntegrity(candidate);
		const project = join(dir, name);
		mkdirSync(project);
		writeFileSync(join(project, "package.json"), JSON.stringify(manifest));
		writeFileSync(join(project, "package-lock.json"), JSON.stringify(candidate));
		const install = () => promisify(execFile)("npm", ["ci", "--ignore-scripts", "--no-audit", "--no-fund",
			"--fetch-retries=0", "--cache", join(project, "cache"), "--registry", base], { cwd: project, timeout: 15_000 });
		if (name === "original") {
			await install();
			assert.equal(readFileSync(join(project, "node_modules/parent/node_modules/child/index.js"), "utf8"), 'module.exports = "original";\n');
			assert.equal(readFileSync(join(project, "package-lock.json"), "utf8"), JSON.stringify(lock));
		} else {
			await assert.rejects(install, (error) => /EINTEGRITY/.test(error.stderr));
		}
	}
});
