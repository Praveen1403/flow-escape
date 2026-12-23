'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const { parse, evaluate, supported, ExpressionError } = require('../runtime/expressions.js');

// Documented examples. Section names are anchors on this page:
//   https://learn.microsoft.com/azure/logic-apps/expression-functions-reference
// Read from MicrosoftDocs/azure-docs, commit a6e09075903ec5ab92b882c725b955182f93edaf,
// articles/logic-apps/expression-functions-reference.md
const owen = `json('{ "customerName": { "firstName": "Sophia", "surName": "Owen" } }')`;
const DOCS = {
  add: [['add(1, 1.5)', 2.5]],
  addDays: [["addDays('2018-03-15T00:00:00Z', 10)", '2018-03-25T00:00:00.0000000Z'], ["addDays('2018-03-15T00:00:00Z', -5)", '2018-03-10T00:00:00.0000000Z']],
  addHours: [["addHours('2018-03-15T00:00:00Z', 10)", '2018-03-15T10:00:00.0000000Z'], ["addHours('2018-03-15T15:00:00Z', -5)", '2018-03-15T10:00:00.0000000Z']],
  addMinutes: [["addMinutes('2018-03-15T00:10:00Z', 10)", '2018-03-15T00:20:00.0000000Z'], ["addMinutes('2018-03-15T00:20:00Z', -5)", '2018-03-15T00:15:00.0000000Z']],
  addProperty: [
    [`addProperty(json('{ "firstName": "Sophia", "lastName": "Owen" }'), 'middleName', 'Anne')`, { firstName: 'Sophia', lastName: 'Owen', middleName: 'Anne' }],
    [`setProperty(${owen}, 'customerName', addProperty(${owen}['customerName'], 'middleName', 'Anne'))`, { customerName: { firstName: 'Sophia', surName: 'Owen', middleName: 'Anne' } }],
  ],
  and: [
    ['and(true, true)', true], ['and(false, true)', false], ['and(false, false)', false],
    ['and(equals(1, 1), equals(2, 2))', true], ['and(equals(1, 1), equals(1, 2))', false], ['and(equals(1, 2), equals(1, 3))', false],
  ],
  array: [["array('hello')", ['hello']]],
  base64ToString: [["base64ToString('aGVsbG8=')", 'hello']],
  bool: [['bool(1)', true], ['bool(0)', false], ['bool(-1)', true], ["bool('true')", true], ["bool('false')", false]],
  chunk: [
    ["chunk('abcdefghijklmnopqrstuvwxyz', 10)", ['abcdefghij', 'klmnopqrst', 'uvwxyz']],
    ['chunk(createArray(1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12), 5)', [[1, 2, 3, 4, 5], [6, 7, 8, 9, 10], [11, 12]]],
  ],
  coalesce: [['coalesce(null, true, false)', true], ["coalesce(null, 'hello', 'world')", 'hello'], ['coalesce(null, null, null)', null]],
  concat: [["concat('Hello', 'World')", 'HelloWorld']],
  contains: [["contains('hello world', 'world')", true], ["contains('hello world', 'universe')", false]],
  convertTimeZone: [
    ["convertTimeZone('2018-01-01T08:00:00.0000000Z', 'UTC', 'Pacific Standard Time')", '2018-01-01T00:00:00.0000000'],
    // The page says T80:00:00, which is not a time. Read as T08:00:00, the value in its first example.
    ["convertTimeZone('2018-01-01T08:00:00.0000000Z', 'UTC', 'Pacific Standard Time', 'D')", 'Monday, January 1, 2018'],
  ],
  createArray: [["createArray('h', 'e', 'l', 'l', 'o')", ['h', 'e', 'l', 'l', 'o']]],
  dayOfWeek: [["dayOfWeek('2018-03-15T13:27:36Z')", 4]],
  // Deprecated with no example of its own: "use base64ToString() instead", so it uses that example.
  decodeBase64: [["decodeBase64('aGVsbG8=')", 'hello']],
  div: [['div(10,5)', 2], ['div(11,5)', 2], ['div(11,5.0)', 2.2], ['div(11.0,5)', 2.2]],
  empty: [["empty('')", true], ["empty('abc')", false]],
  encodeUriComponent: [["encodeUriComponent('https://contoso.com')", 'https%3A%2F%2Fcontoso.com']],
  endsWith: [["endsWith('hello world', 'world')", true], ["endsWith('hello world', 'universe')", false]],
  equals: [['equals(true, 1)', true], ["equals('abc', 'abcd')", false]],
  first: [["first('hello')", 'h'], ['first(createArray(0, 1, 2))', 0]],
  float: [
    ["float('10,000.333')", 10000.333], ["float('10.000,333', 'de-DE')", 10000.333], ["float('12,3,4,5678')", 12345678],
    ["float('1234567,8+')", 12345678], ["float('12345,6,78,-')", -12345678], ["float('-12,345,678,')", -12345678],
    ["float('12345678.-')", -12345678], ["float('.12345678')", 0.12345678],
  ],
  formatDateTime: [
    ["formatDateTime('03/15/2018')", '2018-03-15T00:00:00.0000000'],
    ["formatDateTime('03/15/2018 12:00:00', 'yyyy-MM-ddTHH:mm:ss')", '2018-03-15T12:00:00'],
    ["formatDateTime('01/31/2016', 'dddd MMMM d')", 'Sunday January 31'],
    ["formatDateTime('01/31/2016', 'dddd MMMM d', 'fr-fr')", 'dimanche janvier 31'],
    ["formatDateTime('01/31/2016', 'dddd MMMM d', 'fr-FR')", 'dimanche janvier 31'],
    ["formatDateTime('01/31/2016', 'dddd MMMM d', 'es-es')", 'domingo enero 31'],
  ],
  greater: [['greater(10, 5)', true], ["greater('apple', 'banana')", false]],
  greaterOrEquals: [['greaterOrEquals(5, 5)', true], ["greaterOrEquals('apple', 'banana')", false]],
  guid: [["length(guid('P'))", 38]], // random, so the documented shape is checked below
  if: [["if(equals(1, 1), 'yes', 'no')", 'yes']],
  indexOf: [["indexOf('hello world', 'world')", 6]],
  int: [["int('10')", 10]],
  isFloat: [["isFloat('10,000.00')", true], ["isFloat('10.000,00', 'de-DE')", true]],
  isInt: [["isInt('10')", true]],
  join: [["join(createArray('a', 'b', 'c'), '.')", 'a.b.c']],
  json: [["json('[1, 2, 3]')", [1, 2, 3]], [`json('{"fullName": "Sophia Owen"}')`, { fullName: 'Sophia Owen' }]],
  last: [["last('abcd')", 'd'], ['last(createArray(0, 1, 2, 3))', 3]],
  length: [["length('abcd')", 4], ['length(createArray(0, 1, 2, 3))', 4]],
  less: [['less(5, 10)', true], ["less('banana', 'apple')", false]],
  lessOrEquals: [['lessOrEquals(10, 10)', true], ["lessOrEquals('apply', 'apple')", false]],
  max: [['max(1, 2, 3)', 3], ['max(createArray(1, 2, 3))', 3]],
  min: [['min(1, 2, 3)', 1], ['min(createArray(1, 2, 3))', 1]],
  mod: [['mod(3, 2)', 1], ['mod(-5, 2)', -1], ['mod(4, -3)', 1]],
  mul: [['mul(1, 2)', 2], ['mul(1.5, 2)', 3]],
  not: [['not(false)', true], ['not(true)', false], ['not(equals(1, 2))', true], ['not(equals(1, 1))', false]],
  or: [
    ['or(true, false)', true], ['or(false, false)', false],
    ['or(equals(1, 1), equals(1, 2))', true], ['or(equals(1, 2), equals(1, 3))', false],
  ],
  pow: [['pow(2, 10)', 1024]],
  rand: [['contains(createArray(1, 2, 3, 4), rand(1, 5))', true]], // random, so this checks the documented set of results
  parseDateTime: [
    ["parseDateTime('21052019', 'fr-fr', 'ddMMyyyy')", '2019-05-21T00:00:00.0000000'],
    ["parseDateTime('20190521', 'fr-fr', 'yyyyMMdd')", '2019-05-21T00:00:00.0000000'],
    ["parseDateTime('10/20/2014 15h', 'en-US', 'MM/dd/yyyy HH\\h')", '2014-10-20T15:00:00.0000000'],
  ],
  range: [['range(1, 4)', [1, 2, 3, 4]]],
  replace: [["replace('the old string', 'old', 'new')", 'the new string']],
  setProperty: [
    [`setProperty(json('{ "firstName": "Sophia", "surName": "Owen" }'), 'surName', 'Hartnett')`, { firstName: 'Sophia', surName: 'Hartnett' }],
    [`setProperty(${owen}, 'customerName', setProperty(${owen}['customerName'], 'surName', 'Hartnett'))`, { customerName: { firstName: 'Sophia', surName: 'Hartnett' } }],
  ],
  split: [["split('a_b_c', '_')", ['a', 'b', 'c']], ["split('a_b_c', ' ')", ['a_b_c']]],
  startOfMonth: [["startOfMonth('2018-03-15T13:30:30Z')", '2018-03-01T00:00:00.0000000Z'], ["startOfMonth('2018-03-15T13:30:30Z', 'yyyy-MM-dd')", '2018-03-01']],
  startsWith: [["startsWith('hello world', 'hello')", true], ["startsWith('hello world', 'greetings')", false]],
  string: [['string(10)', '10']],
  strongEquals: [['strongEquals(1, 1.0)', true]],
  sub: [['sub(10.3, .3)', 10]],
  substring: [["substring('hello world', 6, 5)", 'world']],
  toLower: [["toLower('Hello World')", 'hello world']],
  trim: [["trim(' Hello World  ')", 'Hello World']],
  union: [['union(createArray(1, 2, 3), createArray(1, 2, 10, 101))', [1, 2, 3, 10, 101]]],
  uriHost: [["uriHost('https://www.localhost.com:8080')", 'www.localhost.com']],
  uriPath: [["uriPath('https://www.contoso.com/catalog/shownew.htm?date=today')", '/catalog/shownew.htm']],
  utcNow: [
    ['utcNow()', '2025-09-25T05:18:31.3384797Z'], ["utcNow('u')", '2025-09-25 05:18:31Z'],
    ["utcNow('U')", 'Thursday, September 25, 2025 5:18:31 AM'], ["utcNow('d')", '9/25/2025'],
    ["utcNow('D')", 'Thursday, September 25, 2025'], ["utcNow('t')", '5:18 AM'], ["utcNow('T')", '5:18:31 AM'],
    ["utcNow('y')", 'September 2025'], ["utcNow('yyyy')", '2025'], ["utcNow('ddd, d MMM yyyy')", 'Thu, 25 Sep 2025'],
  ],

  actions: [["actions('Get_user').outputs.body.FullName", 'Contoso Corporation']],
  addSeconds: [["addSeconds('2018-03-15T00:00:00Z', 10)", '2018-03-15T00:00:10.0000000Z'], ["addSeconds('2018-03-15T00:00:30Z', -5)", '2018-03-15T00:00:25.0000000Z']],
  addToTime: [["addToTime('2018-01-01T00:00:00Z', 1, 'Day')", '2018-01-02T00:00:00.0000000Z'], ["addToTime('2018-01-01T00:00:00Z', 1, 'Day', 'D')", 'Tuesday, January 2, 2018']],
  base64: [["base64('hello')", 'aGVsbG8=']],
  base64ToJson: [["base64ToJson('eyJuYW1lIjoiQWxpY2UifQ==')", { name: 'Alice' }]],
  convertFromUtc: [
    ["convertFromUtc('2018-01-01T08:00:00.0000000Z', 'Pacific Standard Time')", '2018-01-01T00:00:00.0000000'],
    ["convertFromUtc('2018-01-01T08:00:00.0000000Z', 'Pacific Standard Time', 'D')", 'Monday, January 1, 2018'],
  ],
  convertToUtc: [
    ["convertToUtc('01/01/2018 00:00:00', 'Pacific Standard Time')", '2018-01-01T08:00:00.0000000Z'],
    ["convertToUtc('01/01/2018 00:00:00', 'Pacific Standard Time', 'D')", 'Monday, January 1, 2018'],
  ],
  dataUri: [["dataUri('hello')", 'data:text/plain;charset=utf-8;base64,aGVsbG8=']],
  dataUriToString: [["dataUriToString('data:text/plain;charset=utf-8;base64,aGVsbG8=')", 'hello']],
  dateDifference: [["dateDifference('2015-02-08', '2018-07-30')", '1268.00:00:00']],
  dayOfMonth: [["dayOfMonth('2018-03-15T13:27:36Z')", 15]],
  dayOfYear: [["dayOfYear('2018-03-15T13:27:36Z')", 74]],
  decodeUriComponent: [["decodeUriComponent('https%3A%2F%2Fcontoso.com')", 'https://contoso.com']],
  encodeBase64: [["encodeBase64('hello')", 'aGVsbG8=']],
  getFutureTime: [["getFutureTime(5, 'Day')", '2018-03-06T00:00:00.0000000Z', '2018-03-01T00:00:00.0000000Z'], ["getFutureTime(5, 'Day', 'D')", 'Tuesday, March 6, 2018', '2018-03-01T00:00:00.0000000Z']],
  getPastTime: [["getPastTime(5, 'Day')", '2018-01-27T00:00:00.0000000Z', '2018-02-01T00:00:00.0000000Z'], ["getPastTime(5, 'Day', 'D')", 'Saturday, January 27, 2018', '2018-02-01T00:00:00.0000000Z']],
  intersection: [['intersection(createArray(1, 2, 3), createArray(101, 2, 1, 10), createArray(6, 8, 1, 2))', [1, 2]]],
  lastIndexOf: [["lastIndexOf('hello world hello world', 'world')", 18], ["lastIndexOf('hello world hello world', '')", 22], ["lastIndexOf('', 'a')", -1], ["lastIndexOf('', '')", 0]],
  removeProperty: [[`removeProperty(json('{ "firstName": "Sophia", "middleName": "Anne", "surName": "Owen" }'), 'middleName')`, { firstName: 'Sophia', surName: 'Owen' }]],
  reverse: [['reverse(createArray(0, 1, 2, 3))', [3, 2, 1, 0]]],
  skip: [['skip(createArray(0, 1, 2, 3), 1)', [1, 2, 3]]],
  slice: [
    ["slice('Hello World', 2)", 'llo World'], ["slice('Hello World', 30)", ''], ["slice('Hello World', 10, 2)", ''], ["slice('Hello World', 0)", 'Hello World'],
    ["slice('Hello World', 2, 5)", 'llo'], ["slice('Hello World', 6, 20)", 'World'], ["slice('Hello World', -2)", 'ld'], ["slice('Hello World', 3, -1)", 'lo Worl'], ["slice('Hello World', 3, 3)", ''],
  ],
  startOfDay: [["startOfDay('2018-03-15T13:30:30Z')", '2018-03-15T00:00:00.0000000Z']],
  startOfHour: [["startOfHour('2018-03-15T13:30:30Z')", '2018-03-15T13:00:00.0000000Z']],
  // Its second example has a comma too many ("Monday, January, 1, 2018"), so it is left out.
  subtractFromTime: [["subtractFromTime('2018-01-02T00:00:00Z', 1, 'Day')", '2018-01-01T00:00:00.0000000Z']],
  take: [["take('abcde', 3)", 'abc'], ['take(createArray(0, 1, 2, 3, 4), 3)', [0, 1, 2]]],
  toUpper: [["toUpper('Hello World')", 'HELLO WORLD']],
  uriComponent: [["uriComponent('https://contoso.com')", 'https%3A%2F%2Fcontoso.com']],
  uriComponentToString: [["uriComponentToString('https%3A%2F%2Fcontoso.com')", 'https://contoso.com']],
  uriPathAndQuery: [["uriPathAndQuery('https://www.contoso.com/catalog/shownew.htm?date=today')", '/catalog/shownew.htm?date=today']],
  uriPort: [["uriPort('https://www.localhost:8080')", 8080]],
  uriQuery: [["uriQuery('https://www.contoso.com/catalog/shownew.htm?date=today')", '?date=today']],

  // These read from the run. The page shows the call and describes the result, so the data below follows its examples.
  body: [["body('Get_user')", { FullName: 'Contoso Corporation', Id: 283541717 }]],
  outputs: [["outputs('Get_user')", { statusCode: 200, body: { FullName: 'Contoso Corporation', Id: 283541717 } }]],
  item: [['item().body', 'Hello']],
  items: [["items('myForEachLoopName')", { body: 'Hello' }]],
  parameters: [["parameters('fullName')", 'Sophia Owen']],
  variables: [["variables('numItems')", 20]],
  result: [["result('For_each')", [{ name: 'HTTP', outputs: [{ name: 'HTTP', outputs: { statusCode: 200 } }] }]]],
  trigger: [['trigger().outputs.body', { text: 'hi' }]],
  triggerOutputs: [['triggerOutputs()', { body: { text: 'hi' } }]], // "Shorthand for trigger().outputs"
  triggerBody: [['triggerBody()', { text: 'hi' }]], // "Shorthand for trigger().outputs.body"
  workflow: [['workflow().run.name', 'run-1'], ["workflow()['tags']['flowDisplayName']", 'My flow']],
};

const ctx = {
  now: '2025-09-25T05:18:31.3384797Z',
  trigger: { outputs: { body: { text: 'hi' } } },
  actions: { Get_user: { outputs: { statusCode: 200, body: { FullName: 'Contoso Corporation', Id: 283541717 } } } },
  variables: { numItems: 20 },
  parameters: { fullName: 'Sophia Owen' },
  items: { myForEachLoopName: { body: 'Hello' } },
  item: { body: 'Hello' },
  results: { For_each: [{ name: 'HTTP', outputs: [{ name: 'HTTP', outputs: { statusCode: 200 } }] }] },
  workflow: { name: 'flow-1', run: { name: 'run-1' }, tags: { flowDisplayName: 'My flow' } },
};

for (const [name, cases] of Object.entries(DOCS)) {
  test(`documented: ${name}`, () => {
    for (const [expression, expected, now = ctx.now] of cases) assert.deepEqual(evaluate(`@${expression}`, { ...ctx, now }), expected, expression);
  });
}

test('every supported function has a documented example', () => {
  assert.deepEqual(Object.keys(DOCS).sort(), [...supported].sort());
});

test('guid shapes', () => {
  const hex = (n) => `[0-9a-f]{${n}}`;
  const dashed = `${hex(8)}-${hex(4)}-${hex(4)}-${hex(4)}-${hex(12)}`;
  assert.match(evaluate('@guid()'), new RegExp(`^${dashed}$`));
  assert.match(evaluate("@guid('P')"), new RegExp(`^\\(${dashed}\\)$`));
  assert.match(evaluate("@guid('N')"), new RegExp(`^${hex(32)}$`));
  assert.match(evaluate("@guid('X')"), /^\{0x[0-9a-f]{8},0x[0-9a-f]{4},0x[0-9a-f]{4},\{(0x[0-9a-f]{2},){7}0x[0-9a-f]{2}\}\}$/);
});

// https://learn.microsoft.com/azure/logic-apps/workflow-definition-language-schema#expressions (same commit)
test('documented: whole values, embedded expressions and escapes', () => {
  const run = (text) => evaluate(text, { parameters: { myBirthMonth: 'January', myAge: 42, firstName: 'Sophia', lastName: 'Owen' } });
  for (const [text, expected] of [
    ['Sophia Owen', 'Sophia Owen'], ['array[1]', 'array[1]'], ['@@', '@'], [' @', ' @'],
    ["@parameters('myBirthMonth')", 'January'], ["@{parameters('myBirthMonth')}", 'January'],
    ["@parameters('myAge')", 42], ["@{parameters('myAge')}", '42'],
    ["My age is @{parameters('myAge')}", 'My age is 42'],
    ["@concat('My age is ', string(parameters('myAge')))", 'My age is 42'],
    ["My age is @@{parameters('myAge')}", "My age is @{parameters('myAge')}"],
    ["First name: @{parameters('firstName')} Last name: @{parameters('lastName')}", 'First name: Sophia Last name: Owen'],
    ["Azure @{concat('firstName','', 'LastName')}", 'Azure firstNameLastName'],
    ['@length([1, 2, 3])', 3],
  ]) assert.deepEqual(run(text), expected, text);
});

// https://learn.microsoft.com/azure/logic-apps/workflow-definition-language-schema#operators (same commit)
test('documented: operators', () => {
  const run = (text, body) => evaluate(text, { trigger: { outputs: { body } }, parameters: { customer: { name: 'Ann' }, myArray: [1, 2] } });
  assert.equal(run("@parameters('customer').name"), 'Ann');
  assert.equal(run("@parameters('myArray')[1]"), 2);
  assert.equal(run("@triggerBody()?['ContentData']", { ContentData: 'x' }), 'x');
  assert.equal(run("@triggerBody()?['ContentData']", {}), null);
  assert.equal(run("@triggerBody()?['ContentData']", null), null);
  assert.equal(run("@coalesce(trigger().outputs?.body?['p'], 'default')", {}), 'default');
});

const kind = (expected) => (e) => e instanceof ExpressionError && e.kind === expected;
const throws = (text, context, expected = 'runtime') => assert.throws(() => evaluate(text, context), kind(expected), text);

test('unknown functions fail, even in a branch that would not run', () => {
  throws("@xpath(xml('<a/>'), '/a')", {}, 'unsupported');
  throws("@if(true, 'ok', nope())", {}, 'unsupported');
  throws('@constructor()', {}, 'unsupported');
  throws('@toString()', {}, 'unsupported');
  throws("@convertTimeZone('2018-01-01T00:00:00Z', 'UTC', 'Mars')", {}, 'unsupported'); // or a zone we do not have
  throws("@parseDateTime('20/10/2014', 'fr-fr')", {}, 'unsupported');
});

test('bad syntax fails', () => {
  for (const text of ['@', '@{', '@{}', '@foo', '@concat(', "@concat('a'", "@concat('a',)", "@concat('a') b", '@length("Hello")', "@item()?", "@item()['a'", "@item().", "x @{concat('a') b}", "@contains(@{split('a',',')},'a')"]) {
    assert.throws(() => parse(text), kind('syntax'), text);
  }
});

test('missing data fails unless "?" is used', () => {
  const context = { trigger: { outputs: { body: { a: null, list: [1], text: 'x' } } }, actions: {}, variables: {} };
  assert.equal(evaluate("@triggerBody()?['b']?.c?['d']", context), null);
  assert.equal(evaluate("@triggerBody()['list']?[5]", context), null);
  for (const text of ["@triggerBody()['b']", "@triggerBody()?['b']['c']", "@triggerBody()['a']['b']", "@triggerBody()['list'][5]", "@triggerBody()['text']?['b']", "@outputs('Nope')", "@variables('nope')", "@variables('__proto__')", '@item()', "@triggerBody()['constructor']"]) throws(text, context);
});

test('paths written as one key', () => {
  const context = { trigger: { outputs: { body: { value: [1], '{Link}': 'u' } } }, item: { 'due/at': 1, due: { at: 2 }, a: { 'b/c': 3 } } };
  assert.deepEqual(evaluate("@triggerOutputs()?['body/value']", context), [1]);
  assert.equal(evaluate("@triggerOutputs()?['body/{Link}']", context), 'u');
  assert.equal(evaluate("@item()?['due/at']", context), 1);
  assert.equal(evaluate("@item()['a/b/c']", context), 3);
  assert.equal(evaluate("@item()?['a/x']", context), null);
});

test('text details', () => {
  assert.equal(evaluate("@concat('it''s', ' }')"), "it's }");
  assert.equal(evaluate("a@{concat('}', '@{')}b"), 'a}@{b');
  assert.equal(evaluate("@{null}|@{true}|@{json('{\"a\":[1]}')}"), '|True|{"a":[1]}');
  assert.equal(evaluate('me@contoso.com'), 'me@contoso.com');
  assert.equal(evaluate("@@parameters('x')"), "@parameters('x')");
  assert.equal(evaluate("@{\r\n toLower(\n 'A' ) }"), 'a');
  assert.equal(evaluate("@TOLOWER('A')"), 'a');
  assert.equal(evaluate("@replace('a.a', '.', '$&')"), 'a$&a');
  assert.equal(evaluate("@endsWith('Hello', 'LLO')"), true);
});

test('"if" runs only the chosen branch', () => {
  assert.equal(evaluate("@if(true, 'ok', div(1, 0))"), 'ok');
});

test('wrong input fails instead of guessing', () => {
  for (const text of [
    '@div(5, 0)', '@mod(5, 0)', '@if(1, 2, 3)', "@and(true, 'true')", '@not(null)', '@toLower(null)', '@split(null, 1)', "@greater(1, '2')",
    "@less(1, '2')", "@lessOrEquals(null, 1)", "@greaterOrEquals('1', 1)", "@or(true, 'false')", "@add('1', 2)", '@mul(9007199254740991, 2)',
    '@pow(0, -1)', "@min(1, '2')", '@max([])', '@rand(5, 5)', "@strongEquals(1, '1')", "@bool('yes')", '@bool(1.5)', '@bool(null)',
    "@float('abc')", "@float('')", "@float('-1-')", "@float('1', 'xx-zz')", '@float(null)',
    "@int('1.5')", "@int('')", "@json('{')", "@substring('abc', 1, 5)", "@addProperty(json('{\"a\":1}'), 'a', 2)", '@concat()', "@trim('a', 'b')",
    "@base64ToString('%%%')", "@uriHost('/a')", '@range(0, 100001)', "@union(createArray(1), json('{}'))",
    "@formatDateTime('tomorrow')", "@formatDateTime('2018-02-30')", "@formatDateTime('2018-01-01', 'q')", "@formatDateTime('2018-01-01', 'dddd', 'xx-zz')",
    "@formatDateTime('01/01/2018 13:00 PM')", "@addDays('2018-01-01', 1.5)",
    "@convertTimeZone('2018-01-01T00:00:00Z', 'Pacific Standard Time', 'UTC')",
    "@convertTimeZone('2024-03-10T02:30:00', 'Eastern Standard Time', 'UTC')",
  ]) throws(text);
});

test('wrong input to the simpler functions fails too', () => {
  for (const text of ['@take(createArray(1), -1)', "@skip('abc', 1)", "@reverse('abc')", "@addToTime('2018-01-01', 1, 'Fortnight')", "@decodeUriComponent('%E0%A4')", "@dataUriToString('hello')",
    "@uriPort('/a')", '@toUpper(null)', "@removeProperty('a', 'b')", '@base64(1)', "@slice('abc', '1')", "@base64ToJson('e30')"]) throws(text);
  assert.equal(evaluate("@dateDifference('2024-01-02T00:00:00Z', '2024-01-01T12:30:00.5Z')"), '-11:29:59.5000000');
  assert.equal(evaluate("@uriPort('https://contoso.com')"), 443);
});

test('div keeps floats that are written in the expression', () => {
  for (const [expression, expected] of [
    ["div(float('10'), 4)", 2.5], ["div(add(1.0, 9), 4)", 2.5], ['div(pow(2, 1), 4)', 0.5], ["div(if(true, float('10'), 1), 4)", 2.5],
    ["div(int('10'), 4)", 2], ['div(add(1, 9), 4)', 2], ['div(-7, 2)', -3],
  ]) assert.equal(evaluate(`@${expression}`), expected, expression);
});

test('negative zero is zero', () => {
  for (const text of ['@mod(-4, 2)', '@mul(-1, 0)', '@div(-1, 2)', '@div(-1, 5)', "@int('-0')", "@float('-0.0')", '@-0', '@-0.0', '@sub(-0.0, 0)', '@min(0, -0.0)', "@json('-0')", "@json('[-0.0]')[0]", "@json('{\"a\":{\"b\":-0}}')['a']['b']"]) {
    assert.ok(Object.is(evaluate(text), 0), text);
  }
  assert.equal(evaluate('@equals(mod(-4, 2), 0)'), true);
  assert.equal(evaluate('@contains(createArray(0), mod(-4, 2))'), true);
  assert.deepEqual(evaluate('@union(createArray(0), createArray(mod(-4, 2)))'), [0]);
  assert.equal(evaluate('@string(mod(-4, 2))'), '0');
  assert.equal(evaluate('@string(createArray(mod(-4, 2)))'), '[0]');
});

// https://learn.microsoft.com/azure/logic-apps/expression-functions-reference#contains: "This function is case-sensitive"
test('contains minds letter case, startsWith, endsWith and indexOf do not', () => {
  for (const [text, expected] of [
    ["contains('Hello', 'hello')", false], ["contains(createArray('A'), 'a')", false], [`contains(json('{"Key":1}'), 'key')`, false], [`contains(json('{"Key":1}'), 'Key')`, true],
    ["startsWith('Hello', 'hE')", true], ["indexOf('Hello', 'LL')", 2], ["lastIndexOf('Hello', 'L')", 3],
  ]) assert.equal(evaluate(`@${text}`), expected, text);
});

test('London is an hour ahead of UTC in summer only', () => {
  assert.equal(evaluate("@convertTimeZone('2024-07-01T12:00:00Z', 'UTC', 'GMT Standard Time')"), '2024-07-01T13:00:00.0000000');
  assert.equal(evaluate("@convertTimeZone('2024-01-01T12:00:00Z', 'UTC', 'GMT Standard Time')"), '2024-01-01T12:00:00.0000000');
  assert.equal(evaluate("@convertTimeZone('2024-07-01T12:00:00', 'GMT Standard Time', 'UTC')"), '2024-07-01T11:00:00.0000000Z');
});

// https://learn.microsoft.com/dotnet/standard/base-types/custom-date-and-time-format-strings: "/" and ":" are the culture's
// own separators (tr-TR gives 15.06.2009), month names have a second form next to a day, and some cultures count other years.
test('date formats that depend on a culture stop instead of guessing', () => {
  for (const [format, locale] of [['dd/MM/yyyy', 'de-DE'], ['HH:mm', 'it-IT'], ['d MMMM', 'ru-RU'], ['MMM', 'fr-FR'], ['ddd', 'ru-RU'], ['yyyy', 'th-TH'], ['h tt', 'ja-JP'], ['d', 'de-DE']]) {
    throws(`@formatDateTime('2024-01-31T10:20:00', '${format}', '${locale}')`, {}, 'unsupported');
  }
  for (const [format, locale, expected] of [['dd/MM/yyyy HH:mm', 'en-US', '31/01/2024 10:20'], ["dd''/''MM''/''yyyy", 'de-DE', '31/01/2024'], ['dd.MM.yyyy', 'de-DE', '31.01.2024'], ['MMMM', 'ru-RU', 'январь'], ['d MMMM', 'de-DE', '31 Januar'], ['o', 'th-TH', '2024-01-31T10:20:00.0000000']]) {
    assert.equal(evaluate(`@formatDateTime('2024-01-31T10:20:00', '${format}', '${locale}')`), expected, format);
  }
});

test('adding months stays inside the month, as .NET does', () => {
  assert.equal(evaluate("@addToTime('2024-01-31T00:00:00Z', 1, 'Month')"), '2024-02-29T00:00:00.0000000Z');
  assert.equal(evaluate("@subtractFromTime('2024-02-29T00:00:00Z', 1, 'Year')"), '2023-02-28T00:00:00.0000000Z');
  assert.equal(evaluate("@addToTime('2024-12-15T00:00:00Z', 2, 'month', 'yyyy-MM-dd')"), '2025-02-15');
  assert.equal(evaluate("@addToTime('2024-01-01T00:00:00Z', 1, 'Week', 'yyyy-MM-dd')"), '2024-01-08');
});

test('strongEquals and isFloat details', () => {
  assert.equal(evaluate("@strongEquals('a', 'a', 'b')"), false);
  assert.equal(evaluate("@strongEquals(null, 'a')"), false);
  assert.equal(evaluate("@isFloat('abc')"), false);
  assert.equal(evaluate("@isFloat('1.2.3')"), false);
});

test('dates', () => {
  for (const [expression, expected] of [
    ["formatDateTime('2024-01-15T01:00:00+05:30', 'o')", '2024-01-14T19:30:00.0000000Z'],
    ["convertTimeZone('2024-07-01T12:00:00', 'Eastern Standard Time', 'UTC')", '2024-07-01T16:00:00.0000000Z'],
    ["convertTimeZone('2024-11-03T01:30:00', 'Eastern Standard Time', 'UTC')", '2024-11-03T06:30:00.0000000Z'], // happens twice
    ["convertTimeZone('2024-07-01T12:00:00.1234567Z', 'UTC', 'India Standard Time')", '2024-07-01T17:30:00.1234567'],
    ["formatDateTime('2024-01-05T00:07:09.1200000Z', 'h:m:s.FFF tt zzz')", '12:7:9.12 AM +00:00'],
    ["formatDateTime('2024-01-05', '%d')", '5'],
    ["formatDateTime('2024-01-05', '''day'' d \\d')", 'day 5 d'],
    ["startOfMonth('1969-12-31T23:59:59.9999999Z')", '1969-12-01T00:00:00.0000000Z'],
    ["formatDateTime('01/05/2024 12:30 AM', 'HH:mm')", '00:30'],
  ]) assert.equal(evaluate(`@${expression}`), expected, expression);
});

test('"__proto__" from untrusted data stays plain data', () => {
  const out = evaluate("@setProperty(json('{\"__proto__\":{\"x\":1}}'), '__proto__', json('{\"y\":2}'))");
  assert.equal(Object.getPrototypeOf(out), Object.prototype);
  assert.equal(out.y, undefined);
  assert.equal({}.x, undefined);
  const joined = evaluate("@union(json('{\"a\":1}'), json('{\"__proto__\":{\"polluted\":1}}'))");
  assert.equal(joined.polluted, undefined);
});
