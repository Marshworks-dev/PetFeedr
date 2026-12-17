// node --test test_pie.mjs — the size pies (static/js/pie.js).
// test_feeder.py runs this file too, so the one `python3 -m unittest` covers it.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import { thirdsOf, pieSvg } from './static/js/pie.js';

const filledWedges = svg => (svg.match(/fill="currentColor"/g) || []).length;
const wedges = svg => (svg.match(/<path /g) || []).length;

test('small, medium and large fill one, two and three thirds', () => {
    for (const [cups, filled] of [[1 / 3, 1], [2 / 3, 2], [1, 3]]) {
        const svg = pieSvg(cups);
        assert.equal(wedges(svg), 3);
        assert.equal(filledWedges(svg), filled);
        assert.match(svg, new RegExp(`data-thirds="${filled}"`));
    }
});

test('cups rounded the way the server sends them still count as thirds', () => {
    assert.equal(thirdsOf(0.333), 1);
    assert.equal(thirdsOf(0.667), 2);
});

test('the pie is hidden from screen readers', () => {
    assert.match(pieSvg(1), /aria-hidden="true"/);
});

test('a size the app does not know draws no pie', () => {
    // an old tiny (1/8 cup), the older quarter-cup sizes, and junk
    for (const cups of [0.125, 0.25, 0.5, 0.75, 0, 4 / 3, undefined, null, 'small', NaN]) {
        assert.equal(pieSvg(cups), '', String(cups));
    }
});
