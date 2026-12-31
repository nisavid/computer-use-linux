#!/usr/bin/env node

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { pathToFileURL } from "node:url";

const EXACT_VERSION = /^\d+\.\d+\.\d+(-[\dA-Za-z.-]+)?(\+[\dA-Za-z.-]+)?$/;

/**
 * Validate a project lock before installing executable dependencies.
 * @param {object} lock Parsed npm version 3 lockfile, including its packages map.
 * @param {Record<string, string>} [overrides] The overrides of the package.json beside the lock.
 * @returns {void}
 * @throws {Error} If remote packages lack explicit URLs or authoritative SHA-512 pins,
 *   an override is not one exact version, or a locked copy's version or tarball name
 *   differs from its override.
 */
export function checkLockfileIntegrity(lock, overrides = {}) {
	if (lock.lockfileVersion !== 3 || !lock.packages ||
		typeof lock.packages !== "object" || Array.isArray(lock.packages)) {
		throw new Error("expected a version 3 npm lockfile with packages");
	}
	if (!overrides || typeof overrides !== "object" || Array.isArray(overrides)) {
		throw new Error("package.json overrides must be an object");
	}
	const errors = [];
	for (const [name, version] of Object.entries(overrides)) {
		// An "@" after the first character selects versions of the package by key.
		if (name.lastIndexOf("@") > 0 || typeof version !== "string" || !EXACT_VERSION.test(version)) {
			errors.push(`override ${name}: ${JSON.stringify(version)} is not one exact version of one package name, so it cannot be checked`);
		}
	}
	for (const [path, entry] of Object.entries(lock.packages)) {
		// npm 11 reloads a dependency's published shrinkwrap during ci, replacing
		// even complete outer integrity metadata with the publisher's metadata.
		if (entry.hasShrinkwrap || entry._hasShrinkwrap) {
			errors.push(`${path}: hasShrinkwrap bypasses the checked-in dependency integrity`);
		}
		// A registry entry may omit resolved; npm then fetches name@version.
		// Exempt only the root and explicitly local dependencies.
		if (path === "") continue;
		// npm applies an override by folder name. An aliased install also records
		// the package's real name in the entry, so match both.
		const folder = path.split("node_modules/").pop();
		const name = entry.name ?? folder;
		const overridden = [...new Set([folder, name])].filter((key) => Object.hasOwn(overrides, key));
		for (const key of overridden) {
			if (entry.version !== overrides[key]) {
				errors.push(`${path}: version ${entry.version} does not match override ${overrides[key]}`);
			}
		}
		if (entry.link === true ||
			(typeof entry.resolved === "string" && entry.resolved.startsWith("file:"))) continue;
		if (typeof entry.resolved !== "string" || !/^https?:\/\//i.test(entry.resolved)) {
			errors.push(`${path}: remote tarball requires an explicit HTTP(S) resolved URL`);
		} else if (overridden.length) {
			// npm ci fetches this URL whatever the version field says. Only the
			// registry's /-/<file>.tgz layout names the version in a known place.
			const file = /\/-\/([^/]+\.tgz)$/.exec(entry.resolved.replace(/[?#].*/, ""))?.[1];
			const tarball = `${name.split("/").pop()}-${entry.version}.tgz`;
			if (file && file !== tarball) {
				errors.push(`${path}: resolved URL of an overridden package must name ${tarball}`);
			}
		}
		const digest = typeof entry.integrity === "string"
			? /^sha512-([A-Za-z0-9+/]{86}==)$/.exec(entry.integrity)?.[1]
			: undefined;
		if (!digest || Buffer.from(digest, "base64").toString("base64") !== digest) {
			errors.push(`${path}: remote tarball requires a valid SHA-512 integrity digest`);
		}
	}
	if (errors.length) throw new Error(errors.join("\n"));
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
	const paths = process.argv.slice(2);
	if (!paths.length) throw new Error("usage: check_npm_lockfile_integrity.mjs <package-lock.json> ...");
	for (const path of paths) {
		const { overrides } = JSON.parse(readFileSync(join(dirname(path), "package.json"), "utf8"));
		checkLockfileIntegrity(JSON.parse(readFileSync(path, "utf8")), overrides);
		console.log(`${path}: remote dependency integrity and override versions OK`);
	}
}
