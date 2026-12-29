// Checks the Evidence format (evidence/v1) against its own examples.
//
// Every invalid example breaks exactly one rule, and examples/reasons.json says
// which. Asserting the reason matters: an example rejected because of a typo
// elsewhere would otherwise hide a rule that no longer works.

import assert from "node:assert/strict";
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { test } from "node:test";
import Ajv2020 from "ajv/dist/2020.js";

const root = new URL("../../evidence/", import.meta.url);
const read = (path) => readFileSync(new URL(path, root), "utf8");
const json = (path) => JSON.parse(read(path));
const files = (path) => (existsSync(new URL(path, root)) ? readdirSync(new URL(path, root)).sort() : []);

const ajv = new Ajv2020({ allErrors: true, strict: true, strictRequired: false, strictTypes: false });
ajv.addKeyword({ keyword: "x-publishable", schemaType: "boolean" });

const validators = Object.fromEntries(
	["record", "app", "heartbeats"].map((name) => [name, ajv.compile(json(`v1/${name}.schema.json`))]),
);

// What is wrong and where, in terms any JSON Schema validator can reproduce.
function problems(validate, value) {
	if (validate(value)) return [];
	return validate.errors
		// These two only report that a rule nested in them failed, which is reported too.
		.filter(({ keyword }) => keyword !== "if" && keyword !== "propertyNames")
		.map(({ instancePath, keyword, params }) => {
			const property = params.missingProperty ?? params.additionalProperty;
			return { at: property ? `${instancePath}/${property}` : instancePath, keyword };
		});
}

const reasons = json("v1/examples/reasons.json");
const invalid = [];

for (const [name, validate] of Object.entries(validators)) {
	for (const file of files(`v1/examples/${name}/valid/`)) {
		test(`${name}: ${file} is accepted`, () => {
			assert.deepEqual(problems(validate, json(`v1/examples/${name}/valid/${file}`)), []);
		});
	}
	for (const file of files(`v1/examples/${name}/invalid/`)) {
		const path = `${name}/invalid/${file}`;
		invalid.push(path);
		test(`${name}: ${file} is rejected for its reason only`, () => {
			assert.deepEqual(problems(validate, json(`v1/examples/${path}`)), [reasons[path]]);
		});
	}
}

test("every reason belongs to an example", () => {
	assert.deepEqual(Object.keys(reasons).sort(), invalid.sort());
});

const line = json("v1/record.schema.json").properties;
const group = line.evidence.properties;

test("only these fields may be published", () => {
	const publishable = Object.entries({ time: line.time, level: line.level, msg: line.msg, err: line.err, ...group })
		.filter(([name, field]) => {
			assert.equal(typeof field["x-publishable"], "boolean", `${name} is not marked`);
			return field["x-publishable"];
		})
		.map(([name]) => name);
	assert.deepEqual(publishable.sort(), [
		"app", "cause", "code", "file", "func", "id", "kind", "op", "surface", "time", "v", "version",
	]);
});

test("the document's field table agrees with the schema", () => {
	const rows = [...read("v1/README.md").matchAll(/^\| `(\w+)` \| `(evidence_\w+)` \|.*\| (yes|no) \|$/gm)];
	assert.deepEqual(
		rows.map(([, name, flat, publishable]) => [name, flat, publishable === "yes"]),
		Object.entries(group).map(([name, field]) => [name, `evidence_${name}`, field["x-publishable"]]),
	);
});

test("an app can list exactly the fields of the group", () => {
	assert.deepEqual(json("v1/app.schema.json").properties.fields.items.enum, Object.keys(group));
});

test("heartbeats.json is valid, without duplicates or a day that ends before it starts", () => {
	const expected = json("heartbeats.json");
	assert.deepEqual(problems(validators.heartbeats, expected), []);
	const names = expected.heartbeats.map(({ app, op }) => `${app} ${op}`);
	assert.deepEqual([...new Set(names)], names);
	for (const { app, op, daily } of expected.heartbeats) {
		if (daily) assert.ok(daily.from < daily.by, `${app} ${op}: "from" must be before "by"`);
	}
});
