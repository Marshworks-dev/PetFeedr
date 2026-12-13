// Feed clips: tap a fed dot on Today's bar and a "Watch" button appears under
// it; the clip plays as a flipbook of the camera's frames from just before
// the feed to just after. Clips are plain JPEGs the camera saved
// (camera.py), so there is no video to decode, and nothing downloads until
// a clip is opened.

import { $, $$, html, setHTML, reducedMotion } from '../dom.js';
import { getState } from '../store.js';
import { requestUnlock } from './lock.js';
import { showToast } from '../toast.js';
import { reelStep } from '../history-model.js';

// Frames are 0.5 s apart. A speed is how many frames each tick steps over and
// how long a tick lasts: 16× shows every 4th frame (2 s of real time) per
// 125 ms, so a day's reel glances by in about half a minute; ½× is for
// looking at something. The speed button cycles through them in this order.
const SPEEDS = [
    { label: '16×', words: '16 times', stride: 4, ms: 125 },
    { label: '2×', words: 'double', stride: 1, ms: 250 },
    { label: '½×', words: 'half', stride: 1, ms: 1000 },
];
const REEL_SPEED = 0;
const CLIP_SPEED = 1;   // a single clip keeps the 2× it always had

let timeline = null;   // the latest timeline state, for the active dot's clips
let player = null;     // { clip, frames: [Image], index, timer }

function activeEntry() {
    const dot = $('#timeline-body .timeline-dot.active');
    if (!dot || !timeline) return null;
    const key = dot.dataset.key;
    return timeline.slots.find(s => s.key === key && !dot.classList.contains('extra'))
        || (timeline.extras || []).find(x => x.key === key && dot.classList.contains('extra'))
        || null;
}

function renderRow() {
    const row = $('#clip-row');
    const entry = activeEntry();
    const clips = entry?.clips || [];
    const note = entry?.clip_note;
    row.hidden = !clips.length && !note;
    if (row.hidden) {
        setHTML(row, html``);
        return;
    }
    // Clips need the unlock once a passcode is set (lock_routes.py)
    const locked = isLocked();
    // Rebuilt only when what it shows changed, so a poll doesn't steal focus
    const key = JSON.stringify([clips.map(c => c.id), note, locked]);
    if (row.dataset.key === key) return;
    row.dataset.key = key;
    setHTML(row, html`${clips.map(c => html`
        <button type="button" class="clip-watch" data-clip="${c.id}">${locked ? 'Unlock to watch' : '▶ Watch'} ${c.title}</button>`)}
        ${note ? html`<span class="clip-note">${note}</span>` : ''}`);
}

const isLocked = () => {
    const lock = getState()?.lock;
    return Boolean(lock && lock.set && !lock.unlocked);
};

export function renderClips(state) {
    timeline = state;
    renderRow();
}

// The lock changed: the Watch buttons say whether they need the unlock
export function renderClipsLock() {
    renderRow();
}

function frameUrl(clip, i) {
    return `/camera/clips/${encodeURIComponent(clip.id)}/${i}.jpg`;
}

// A reel is a day's clips back to back, so frames load as they come up
// rather than hundreds at once
const PREFETCH = 12;

function segmentAt(index) {
    const { segments } = player;
    let n = segments.length - 1;
    while (n > 0 && segments[n].start > index) n--;
    return n;
}

function frame(index) {
    if (!player.frames[index]) {
        const seg = player.segments[segmentAt(index)];
        const img = new Image();
        img.src = frameUrl(seg.clip, index - seg.start);
        player.frames[index] = img;
    }
    return player.frames[index];
}

function show(index) {
    player.index = index;
    const n = segmentAt(index);
    const { clip, start } = player.segments[n];
    const img = $('#clip-frame');
    img.src = frame(index).src;
    // Ahead by the frames playback will actually show at this speed
    for (let i = index, k = 0; k < PREFETCH; k++) {
        i = nextIndex(i);
        if (i === null) break;
        frame(i);
    }
    $('#clip-scrub').value = index;
    const reel = player.segments.length > 1;
    const caption = index - start < clip.landed ? 'Before the food lands' : 'After the food lands';
    $('#clip-caption').textContent = reel ? `${clip.title} · ${caption}` : caption;
    img.alt = `Camera view of the feeding bowl, ${clip.title}, ${caption.toLowerCase()}`;
    if (reel && player.chapter !== n) {
        player.chapter = n;
        for (const b of $$('#clip-chapters [data-chapter]')) {
            const current = Number(b.dataset.chapter) === n;
            b.setAttribute('aria-current', String(current));
            // Playback walks along the row; keep the playing meal in view
            if (current) b.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        }
    }
}

// The frame after `index` at the current speed, or null at the end. A step
// never jumps past the start of the next clip, so each clip opens on its
// first frame
function nextIndex(index) {
    return reelStep(player.segments.map(s => s.start), player.frames.length, index, SPEEDS[player.speed].stride);
}

function setPlaying(playing) {
    clearInterval(player.timer);
    player.timer = null;
    const button = $('#clip-play');
    button.textContent = playing ? 'Pause' : 'Play';
    button.setAttribute('aria-pressed', String(playing));
    if (!playing) return;
    // Play again from the start once it has run out
    if (nextIndex(player.index) === null) show(0);
    player.timer = setInterval(() => {
        const next = nextIndex(player.index);
        if (next === null) {
            setPlaying(false);
            return;
        }
        // A frame still downloading holds the flipbook rather than flashing blank
        if (frame(next).complete) show(next);
    }, SPEEDS[player.speed].ms);
}

function setSpeed(speed) {
    player.speed = speed;
    const { label, words } = SPEEDS[speed];
    const button = $('#clip-speed');
    button.textContent = label;
    button.setAttribute('aria-label', `Speed: ${words}. Tap to change`);
    if (player.timer) setPlaying(true);   // the new tick takes over at once
}

function openFlipbook(clips, title) {
    let total = 0;
    const segments = clips.map(clip => {
        const seg = { clip, start: total };
        total += clip.frames;
        return seg;
    });
    player = { segments, frames: new Array(total).fill(null), index: 0, timer: null, chapter: null,
               speed: CLIP_SPEED };
    setSpeed(clips.length > 1 ? REEL_SPEED : CLIP_SPEED);
    $('#clip-title').textContent = title;
    $('#clip-scrub').max = total - 1;
    const chapters = $('#clip-chapters');
    chapters.hidden = clips.length < 2;
    setHTML(chapters, clips.length < 2 ? html`` : html`${clips.map((c, n) => html`
        <button type="button" class="clip-chapter" data-chapter="${n}" aria-current="false"
            aria-label="Jump to ${c.title}">${c.short || c.title}</button>`)}`);
    $('#clip-player').showModal();
    // Reduced motion: no flipbook until asked; open on the food that landed
    if (reducedMotion()) {
        show(Math.min(clips[0].landed, clips[0].frames - 1));
        setPlaying(false);
    } else {
        show(0);
        setPlaying(true);
    }
}

// Also opened from the bowl history (cards/history.js), over its dialog
export function openClip(clip) {
    openFlipbook([clip], clip.title);
}

// The daily digest's link: /#reel=<window end>. The day's clips play back
// to back with one scrubber; a meal's button jumps to its clip
const REEL_LINK = /^#reel=(\d{4}-\d{2}-\d{2}T\d{6})$/;

export async function openReelLink() {
    const m = REEL_LINK.exec(location.hash);
    if (!m) return;
    // Off the address, so a reload or the next poll doesn't reopen it
    history.replaceState(null, '', location.pathname + location.search);
    const url = `/api/camera/reel?end=${encodeURIComponent(m[1])}`;
    const get = () => fetch(url, { headers: { Accept: 'application/json' }, cache: 'no-store' });
    if (isLocked() && !(await requestUnlock())) return;
    let resp;
    try {
        resp = await get();
        if (resp.status === 401) {
            if (!(await requestUnlock(true))) return;
            resp = await get();
        }
    } catch {
        showToast("Couldn't reach the feeder for the reel", 'error');
        return;
    }
    const body = await resp.json().catch(() => null);
    const clips = body?.data?.clips || [];
    if (!resp.ok || !body?.success) showToast("Couldn't load the reel", 'error');
    else if (!clips.length) showToast('No feed clips from that day');
    else openFlipbook(clips, 'Last 24 hours of meals');
}

export function initClips() {
    const body = $('#timeline-body');
    // After the timeline's own handler has toggled the dot
    body.addEventListener('click', e => { if (e.target.closest('.timeline-dot')) renderRow(); });
    body.addEventListener('keydown', e => {
        if (e.target.closest('.timeline-dot') && (e.key === 'Enter' || e.key === ' ')) renderRow();
    });

    $('#clip-row').addEventListener('click', e => {
        const button = e.target.closest('[data-clip]');
        const clip = button && activeEntry()?.clips.find(c => c.id === button.dataset.clip);
        if (!clip) return;
        if (isLocked()) requestUnlock().then(unlocked => { if (unlocked) openClip(clip); });
        else openClip(clip);
    });

    const dialog = $('#clip-player');
    $('#clip-play').addEventListener('click', () => setPlaying(!player.timer));
    $('#clip-speed').addEventListener('click', () => setSpeed((player.speed + 1) % SPEEDS.length));
    $('#clip-scrub').addEventListener('input', e => {
        setPlaying(false);
        show(Number(e.target.value));
    });
    $('#clip-chapters').addEventListener('click', e => {
        const button = e.target.closest('[data-chapter]');
        const seg = button && player?.segments[Number(button.dataset.chapter)];
        if (seg) show(seg.start);
    });
    $('#clip-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('click', e => { if (e.target === dialog) dialog.close(); });
    dialog.addEventListener('close', () => {
        if (!player) return;
        clearInterval(player.timer);
        // Stop any frames still downloading
        for (const img of player.frames) if (img) img.src = '';
        player = null;
    });
}

export const clipPlayerOpen = () => $('#clip-player').open;
