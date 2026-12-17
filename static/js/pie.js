// A size as a pie: one, two or three thirds of a cup filled. Pure markup, no
// DOM, so node can test it (test_pie.mjs). Hand-written SVG; the only input
// is a number, so nothing from state reaches the markup.

// The three wedges of a circle of radius 7 at (8, 8), clockwise from the top
const WEDGES = [
    'M8 8 L8 1 A7 7 0 0 1 14.06 11.5 Z',
    'M8 8 L14.06 11.5 A7 7 0 0 1 1.94 11.5 Z',
    'M8 8 L1.94 11.5 A7 7 0 0 1 8 1 Z',
];

// How many thirds of a cup a size is, or 0 for anything that isn't whole
// thirds between 1 and 3 (an older size such as a tiny's 1/8 cup)
export function thirdsOf(cups) {
    const thirds = Number(cups) * 3;
    const whole = Math.round(thirds);
    return Math.abs(thirds - whole) < 0.01 && whole >= 1 && whole <= 3 ? whole : 0;
}

// The pie for a size of `cups`, or '' when the size has no pie. Decorative:
// the size's name stays as text beside it, so it is hidden from screen readers.
export function pieSvg(cups) {
    const filled = thirdsOf(cups);
    if (!filled) return '';
    const wedges = WEDGES.map((d, i) =>
        `<path d="${d}" fill="${i < filled ? 'currentColor' : 'none'}"/>`).join('');
    return `<svg class="size-pie" data-thirds="${filled}" viewBox="0 0 16 16" aria-hidden="true" focusable="false" `
        + `stroke="currentColor" stroke-width="1" stroke-linejoin="round">${wedges}</svg>`;
}
