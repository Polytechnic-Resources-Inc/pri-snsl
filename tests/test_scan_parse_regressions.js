// Regression tests against live parse helpers in app.js (not a copied snippet).
// Run: node tests/test_scan_parse_regressions.js

const fs = require('fs');
const path = require('path');
const vm = require('vm');

function loadParse() {
    const src = fs.readFileSync(path.join(__dirname, '..', 'app.js'), 'utf8');
    const configStart = src.indexOf('const BARCODE_VALIDATION = {');
    const configEnd = src.indexOf('// ===== SUMMARY =====');
    const fnStart = src.indexOf('function cleanSerialNumber');
    const fnEnd = src.indexOf('// History and Status helpers');
    if (configStart < 0 || configEnd < 0 || fnStart < 0 || fnEnd < 0) {
        throw new Error('Could not slice parse helpers from app.js');
    }
    const context = {
        console,
        // Real mapping used for synthetic MGCK2 (536723-001) GS1 fixtures below.
        PART_NUMBER_MAP: {
            '0100810016250265': '536713-002',
            '0100810016250302': '536719-001',
            '0100810016250289': '536723-001',
        },
    };
    vm.runInNewContext(src.slice(configStart, configEnd) + '\n' + src.slice(fnStart, fnEnd), context);
    return context;
}

function resolveScan(p, raw) {
    const validation = p.validateRawBarcode(raw);
    const parsed = p.resolveScannedPart(raw);
    if (parsed.blockedReason) {
        return { validation, blockedReason: parsed.blockedReason, part: 'UNKNOWN', serial: '' };
    }
    return {
        validation,
        part: parsed.part || 'UNKNOWN',
        serial: p.cleanSerialNumber(parsed.serial),
    };
}

const p = loadParse();
const tests = [];

function test(desc, fn) {
    tests.push({ desc, fn });
}

test('PUL9000K HIBC scan with truncated payload is rejected before queueing', () => {
    const raw = '+B446PUL9000K0/$+PU6Z';
    const r = resolveScan(p, raw);
    if (r.validation.valid !== true) throw new Error('raw validation unexpectedly failed');
    if (r.part !== 'PUL9000K') throw new Error('part ' + r.part);
    if (r.serial !== 'PU6') throw new Error('serial ' + r.serial);
    const result = p.validateParsedScan(r.part, r.serial);
    if (result.valid !== false) throw new Error('expected parsed serial to be rejected');
});

test('PUL9000K complete HIBC barcode produces an accepted serial', () => {
    const r = resolveScan(p, '+B446PUL9000K0/$+PUL9000K296890');
    if (r.part !== 'PUL9000K') throw new Error('part ' + r.part);
    if (r.serial !== 'PUL9000K29689') throw new Error('serial ' + r.serial);
    const result = p.validateParsedScan(r.part, r.serial);
    if (!result || result.valid !== true) throw new Error('expected valid PUL9000K serial to pass');
});

test('HIBC P5557100 with trailing $ keeps 9-digit serial (prod 41264)', () => {
    const r = p.parsePN_SN('+B446P55571001/$+710010217$');
    if (r.part !== 'P5557100') throw new Error('part ' + r.part);
    if (r.serial !== '710010217') throw new Error('serial ' + r.serial);
});

test('HIBC P5557100 without check char keeps last serial digit (prod 41262)', () => {
    const r = p.parsePN_SN('+B446P55571001/$+710010216');
    if (r.part !== 'P5557100') throw new Error('part ' + r.part);
    if (r.serial !== '710010216') throw new Error('serial ' + r.serial);
});

test('HIBC P5557100E strips letter check char (prod 41261)', () => {
    const r = p.parsePN_SN('+B446P5557100E1/$+7100E11238S');
    if (r.part !== 'P5557100E') throw new Error('part ' + r.part);
    if (r.serial !== '7100E11238') throw new Error('serial ' + r.serial);
});

test('HIBC P5557100 numeric leftover check digit still trimmed to 9', () => {
    const r = p.parsePN_SN('+B446P55571001/$+7100102167');
    if (r.serial !== '710010216') throw new Error('serial ' + r.serial);
});

test('HIBC 757E2 mixed serial does not strip last digit (v8.8.3)', () => {
    const r = p.parsePN_SN('+B446757E21/$+R757E210173');
    if (r.part !== '757E2') throw new Error('part ' + r.part);
    if (r.serial !== 'R757E210173') throw new Error('serial ' + r.serial);
});

test('HIBC 757WM keeps 6-digit serial when gun omits check char (prod 43037)', () => {
    const r = p.parsePN_SN('+B446757WM1/$+R757WM102838');
    if (r.part !== '757WM') throw new Error('part ' + r.part);
    if (r.serial !== 'R757WM102838') throw new Error('serial ' + r.serial);
});

test('HIBC 757WM still strips letter/special check char', () => {
    const r = p.parsePN_SN('+B446757WM1/$+R757WM102837.');
    if (r.part !== '757WM') throw new Error('part ' + r.part);
    if (r.serial !== 'R757WM102837') throw new Error('serial ' + r.serial);
});

test('HIBC 757WM still strips leftover numeric check digit after 6 serial digits', () => {
    const r = p.parsePN_SN('+B446757WM1/$+R757WM1027991');
    if (r.serial !== 'R757WM102799') throw new Error('serial ' + r.serial);
});

test('chopped GS1 starting with 01 still recovers MGC serial (dashboard UNKNOWN Sep 14)', () => {
    const raw = '0100162502651126082521MGC2903514';
    const r = resolveScan(p, raw);
    if (r.serial !== 'MGC2903514') throw new Error('serial ' + r.serial);
    if (r.part !== '536713-002' && r.part !== 'MGC') throw new Error('part ' + r.part);
});

test('chopped GS1 missing 01 recovers MGC from date+AI 21', () => {
    const raw = '62502651126082521MGC2903674';
    const r = resolveScan(p, raw);
    if (r.serial !== 'MGC2903674') throw new Error('serial ' + r.serial);
    if (r.part !== '536713-002' && r.part !== 'MGC') throw new Error('part ' + r.part);
});

test('recoverTruncatedGs1 finds 21MGC even when raw starts with 01', () => {
    const rec = p.recoverTruncatedGs1('0100162502651126082521MGC2903514', p.PART_NUMBER_MAP);
    if (!rec) throw new Error('no recovery');
    if (rec.serial !== 'MGC2903514') throw new Error('serial ' + rec.serial);
});

test('GS1 MGC756NWS maps to 536756-NWS and strips MGC from serial (prod 42930)', () => {
    const raw = '01008100162511561126093021MGC756NWS10027';
    const r = resolveScan(p, raw);
    if (r.validation.valid !== true) throw new Error('raw validation unexpectedly failed');
    if (r.part !== '536756-NWS') throw new Error('part ' + r.part);
    if (r.serial !== '756NWS10027') throw new Error('serial ' + r.serial);
});

test('GS1 MGC756NWS still parses when GTIN is in part_map as a different 536756 SKU', () => {
    const mapped = loadParse();
    mapped.PART_NUMBER_MAP['0100810016251156'] = '536756-NW';
    const r = resolveScan(mapped, '01008100162511561126093021MGC756NWS10026');
    if (r.part !== '536756-NWS') throw new Error('part ' + r.part);
    if (r.serial !== '756NWS10026') throw new Error('serial ' + r.serial);
});

test('GS1 MGC756NW without S maps to 536756-NW and strips MGC (prod 42474)', () => {
    const r = resolveScan(p, '01008100162511561123052321MGC756NW10023');
    if (r.part !== '536756-NW') throw new Error('part ' + r.part);
    if (r.serial !== '756NW10023') throw new Error('serial ' + r.serial);
});

test('existing 100756NW serials are not stolen by the MGC 536756-NWS rule', () => {
    const part = p.extractPartFromSerial('756NW15166');
    if (part !== '100756NW') throw new Error('part ' + part);
});

// ===== FIL7958 HIBC strict format guard =====

test('HIBC FIL7958 full barcode with no check char keeps all 5 serial digits', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL795812345');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== 'FIL7958') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial);
});

test('HIBC FIL7958 with trailing letter check char is stripped normally', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL795812345A');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== 'FIL7958') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial);
});

test('HIBC FIL7958 with a single numeric check digit keeps all 5 serial digits', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL7958123459');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== 'FIL7958') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial);
});

test('HIBC FIL7958 short serial (4 digits) is rejected, not truncated/guessed', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL79581234');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

test('HIBC FIL7958 6 trailing digits is 5 serial digits + 1 numeric check (not overlong)', () => {
    // Spec: "exactly five serial digits, optional single HIBC check incl numeric" —
    // a 6th trailing digit is the allowed numeric check char, not a 6th serial digit.
    const r = resolveScan(p, '+B446FIL79581/$+FIL7958123456');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== 'FIL7958') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial);
});

test('HIBC FIL7958 overlong serial (7+ digits, no valid check demarcation) is rejected', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL79581234567');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

test('HIBC FIL7958 non-matching prefix is rejected before cleaning/fallback', () => {
    const r = resolveScan(p, '+B446FIL79581/$+FIL795X12345');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

// ===== FIL7958 HIBC punctuation / trimmed-space check char =====

test('HIBC FIL7958 accepts punctuation check chars (-.$/+%)', () => {
    for (const ch of ['-', '.', '$', '/', '+', '%']) {
        const r = resolveScan(p, '+B446FIL79581/$+FIL795812345' + ch);
        if (r.blockedReason) throw new Error('unexpectedly blocked for "' + ch + '": ' + r.blockedReason);
        if (r.part !== 'FIL7958') throw new Error('part ' + r.part + ' for char ' + ch);
        if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial + ' for char ' + ch);
    }
});

test('HIBC FIL7958 tolerates a stray embedded space (trimmed before matching)', () => {
    const r = resolveScan(p, '+B446FIL79581/$+ FIL795812345');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== 'FIL7958') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL795812345') throw new Error('serial ' + r.serial);
});

test('bare short FIL7958 serial (no HIBC wrapper) is still blocked by validateParsedScan', () => {
    const result = p.validateParsedScan('FIL7958', 'FIL79581234');
    if (result.valid !== false) throw new Error('expected short bare FIL7958 serial to be rejected');
});

// ===== Dropped-digit fix for FIL9000 / 790E2 / 759E2 (same class as 757WM) =====

test('HIBC FIL9000 keeps all 5 serial digits when check char is omitted', () => {
    const r = p.parsePN_SN('+B446FIL90001/$+FIL900012345');
    if (r.part !== 'FIL9000') throw new Error('part ' + r.part);
    if (r.serial !== 'FIL900012345') throw new Error('serial ' + r.serial);
});

test('HIBC FIL9000 still strips a real trailing numeric check digit', () => {
    const r = p.parsePN_SN('+B446FIL90001/$+FIL9000123450');
    if (r.serial !== 'FIL900012345') throw new Error('serial ' + r.serial);
});

test('HIBC 790E2 (R790E + 6 digits) keeps last digit when check char is omitted', () => {
    const r = p.parsePN_SN('+B446790E21/$+R790E102838');
    if (r.part !== '790E2') throw new Error('part ' + r.part);
    if (r.serial !== 'R790E102838') throw new Error('serial ' + r.serial);
});

test('HIBC 790E2 still strips a real trailing numeric check digit', () => {
    const r = p.parsePN_SN('+B446790E21/$+R790E1028380');
    if (r.serial !== 'R790E102838') throw new Error('serial ' + r.serial);
});

test('HIBC 759E2 (R759E + 6 digits) keeps last digit when check char is omitted', () => {
    const r = p.parsePN_SN('+B446759E21/$+R759E209173');
    if (r.part !== '759E2') throw new Error('part ' + r.part);
    if (r.serial !== 'R759E209173') throw new Error('serial ' + r.serial);
});

test('HIBC 759E2 still strips a real trailing numeric check digit', () => {
    const r = p.parsePN_SN('+B446759E21/$+R759E2091730');
    if (r.serial !== 'R759E209173') throw new Error('serial ' + r.serial);
});

test('existing 100759E2 (759E + 7 digits) behavior is unchanged', () => {
    const r = p.parsePN_SN('+B446100759E21/$+759E2109879');
    if (r.part !== '100759E2') throw new Error('part ' + r.part);
    if (r.serial !== '759E2109879') throw new Error('serial ' + r.serial);
});

// ===== 536723-001 MGCK2 / MGCK2S: GS1 AI 21 position + confirmed digit counts =====

test('GS1 MGCK2 (5 digits) with AI 21 present maps to 536723-001 (real mapping 0100810016250289)', () => {
    const r = resolveScan(p, '0100810016250289' + '21MGCK212345');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== '536723-001') throw new Error('part ' + r.part);
    if (r.serial !== 'MGCK212345') throw new Error('serial ' + r.serial);
});

test('GS1 MGCK2 (6 digits) with AI 21 present maps to 536723-001', () => {
    const r = resolveScan(p, '0100810016250289' + '21MGCK2123456');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== '536723-001') throw new Error('part ' + r.part);
    if (r.serial !== 'MGCK2123456') throw new Error('serial ' + r.serial);
});

test('GS1 MGCK2S (6 digits) with AI 21 present also maps to 536723-001 (same part as MGCK2)', () => {
    const r = resolveScan(p, '0100810016250289' + '21MGCK2S123456');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== '536723-001') throw new Error('part ' + r.part);
    if (r.serial !== 'MGCK2S123456') throw new Error('serial ' + r.serial);
});

test('GS1 MGCK2 after optional standard date AI still requires AI 21 next', () => {
    const r = resolveScan(p, '0100810016250289' + '11250601' + '21MGCK212345');
    if (r.blockedReason) throw new Error('unexpectedly blocked: ' + r.blockedReason);
    if (r.part !== '536723-001') throw new Error('part ' + r.part);
    if (r.serial !== 'MGCK212345') throw new Error('serial ' + r.serial);
});

test('GS1 MGCK2 missing AI 21 marker is blocked, even though the serial alone looks valid', () => {
    const r = resolveScan(p, '0100810016250289' + '11250601' + 'MGCK212345');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

test('GS1 MGCK2 with wrong digit count (4 digits) is blocked, not guessed', () => {
    const r = resolveScan(p, '0100810016250289' + '11250601' + '21MGCK21234');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

test('GS1 MGCK2S with wrong digit count (7 digits) is blocked, not guessed', () => {
    const r = resolveScan(p, '0100810016250289' + '11250601' + '21MGCK2S1234567');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

test('extractPartFromSerial MGCK1S / bare MGCK mapping is unchanged', () => {
    if (p.extractPartFromSerial('MGCK1S60950') !== '536719-001S') throw new Error('MGCK1S regressed');
    if (p.extractPartFromSerial('MGCK160950') !== '536719-001') throw new Error('bare MGCK regressed');
});

test('extractPartFromSerial has no bare MGCK2/MGCK2S special-case (falls through to bare MGCK)', () => {
    // The 536723-001 mapping is enforced only on the real mapped GS1 prefix
    // (see resolveScan tests above); a bare serial with no GTIN uses the
    // pre-existing generic MGCK fallback, same as any other MGCK-prefixed text.
    if (p.extractPartFromSerial('MGCK212345') !== '536719-001') throw new Error('bare MGCK2 should fall through to 536719-001, got ' + p.extractPartFromSerial('MGCK212345'));
    if (p.extractPartFromSerial('MGCK2S123456') !== '536719-001') throw new Error('bare MGCK2S should fall through to 536719-001, got ' + p.extractPartFromSerial('MGCK2S123456'));
});

test('GS1 MGCK2S with six garbage digits before the serial (missing/misplaced AI 21) is blocked on the mapped 536723-001 GTIN', () => {
    // Real-world malformed case the prior fix missed: the generic date-AI slicer
    // consumed "11250601" as a date, leaving "123456MGCK2S123456" — a run of six
    // digits immediately before MGCK2S with NO AI 21 marker at all. Because the
    // GTIN prefix already maps to 536723-001, this must block, not fall through
    // to the mapped part with a bogus/guessed serial.
    const r = resolveScan(p, '0100810016250289' + '11250601' + '123456MGCK2S123456');
    if (!r.blockedReason) throw new Error('expected block, got part=' + r.part + ' serial=' + r.serial);
});

// Direct checks on the Enter handler’s resolver before final cleanup.

test('resolveScannedPart (real handler helper) short-circuits on blockedReason instead of falling back', () => {
    const raw = '0100810016250289' + '11250601' + 'MGCK212345'; // missing AI 21 marker
    const resolved = p.resolveScannedPart(raw);
    if (!resolved.blockedReason) throw new Error('expected blockedReason, got ' + JSON.stringify(resolved));
});

test('resolveScannedPart (real handler helper) still resolves a normal GS1 MGCK2 scan', () => {
    const raw = '0100810016250289' + '21MGCK212345';
    const resolved = p.resolveScannedPart(raw);
    if (resolved.blockedReason) throw new Error('unexpectedly blocked: ' + resolved.blockedReason);
    if (resolved.part !== '536723-001') throw new Error('part ' + resolved.part);
    if (resolved.serial !== 'MGCK212345') throw new Error('serial ' + resolved.serial);
});

let passed = 0;
let failed = 0;
for (const t of tests) {
    try {
        t.fn();
        passed++;
        console.log('PASS', t.desc);
    } catch (e) {
        failed++;
        console.log('FAIL', t.desc, e.message);
    }
}
console.log(`RESULT ${passed} passed, ${failed} failed`);
process.exit(failed ? 1 : 0);
