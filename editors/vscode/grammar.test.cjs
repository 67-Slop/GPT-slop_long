const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { before, test } = require("node:test");
const onig = require("vscode-oniguruma");
const tm = require("vscode-textmate");
const { contributes } = require("./package.json");

let grammar;
before(async () => {
  const declaration = contributes.grammars[0];
  const wasm = fs.readFileSync(require.resolve("vscode-oniguruma/release/onig.wasm"));
  await onig.loadWASM(wasm);
  const registry = new tm.Registry({
    onigLib: Promise.resolve(onig),
    loadGrammar: async () => require(declaration.path),
  });
  grammar = await registry.loadGrammar(declaration.scopeName);
});

function tokenize(source) {
  let stack = tm.INITIAL;
  const tokens = [];
  for (const line of source.split(/\r?\n/)) {
    const result = grammar.tokenizeLine(line, stack);
    stack = result.ruleStack;
    for (const token of result.tokens) {
      const text = line.slice(token.startIndex, token.endIndex);
      if (text.trim()) tokens.push([text, token.scopes.at(-1)]);
    }
  }
  return tokens;
}

test("function names, parameters, call phrases and return values", () => {
  const source = fs.readFileSync(path.join(__dirname, "../../examples/factorial.long"), "utf8");
  const tokens = tokenize(source);
  const names = tokens.filter(([, scope]) => scope === "entity.name.function.long");
  assert.equal(names[0][0], "沿最小变更半径逐层下沉，回流时再按入场水位归集");
  assert.deepEqual(names[1], names[0]);
  const scopes = new Map(tokens);
  assert.equal(tokens.find(([text]) => text === "本层水位")[1], "variable.parameter.long");
  assert.equal(scopes.get("本层水位"), "variable.other.readwrite.long");
  assert.equal(scopes.get("需要注意的是"), "keyword.control.conditional.long");
  assert.equal(scopes.get("原口径提请承接"), "punctuation.separator.phrase.long");
  assert.equal(scopes.get("本轮按"), "keyword.control.return.long");
  assert.equal(scopes.get("交付结论"), "entity.name.type.long");
  assert.equal(scopes.get("写入失败"), "variable.other.constant.enum.long");
});

test("logical operators respect Chinese identifier boundaries", () => {
  assert.deepEqual(tokenize("不代表性 不代表 已坐实 不等于 尚无实据；"), [
    ["不代表性", "variable.other.readwrite.long"],
    ["不代表", "keyword.operator.logical.long"],
    ["已坐实", "constant.language.long"],
    ["不等于", "keyword.operator.logical.long"],
    ["尚无实据", "constant.language.long"],
    ["；", "punctuation.separator.long"],
  ]);
});

test("a literal or comment cannot color the next line", () => {
  const scopes = new Map(tokenize('"不等于//\\n" // 本轮按\n"未完成\n本轮按 0x1f 按位与 42 原样交回上游'));
  assert.equal(scopes.get("不等于//"), "string.quoted.double.long");
  assert.equal(scopes.get("\\n"), "constant.character.escape.long");
  assert.equal(scopes.get("// 本轮按"), "comment.line.double-slash.long");
  assert.equal(scopes.get("本轮按"), "keyword.control.return.long");
  assert.equal(scopes.get("0x1f"), "constant.numeric.hex.long");
  assert.equal(scopes.get("按位与"), "keyword.operator.bitwise.long");
  assert.equal(scopes.get("42"), "constant.numeric.decimal.long");
});
