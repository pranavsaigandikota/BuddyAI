const root = document.documentElement;
const palettePanel = document.querySelector('#palette');
const paletteToggle = document.querySelector('.mix-button');
const mixButtons = [...palettePanel.querySelectorAll('[data-mix]')];
const creatures = [...document.querySelectorAll('.creature')];
const canvas = document.querySelector('#orbit');

function drawOrbit() {
  const ctx = canvas.getContext('2d');
  if (!ctx) return;
  const css = getComputedStyle(root);
  const chalk = css.getPropertyValue('--chalk').trim();
  const accent = css.getPropertyValue('--accent').trim();
  let seed = 1742;
  function random() {
    seed = (Math.imul(seed, 1664525) + 1013904223) >>> 0;
    return seed / 4294967296;
  }
  const center = [258, 217];
  ctx.clearRect(0, 0, canvas.width, canvas.height);
  ctx.lineCap = 'round';
  function sketch(points, color, opacity) {
    ctx.strokeStyle = color;
    for (let pass = 0; pass < 3; pass += 1) {
      ctx.globalAlpha = opacity * (pass === 0 ? 1 : .35);
      ctx.lineWidth = pass === 0 ? 1.15 : .65;
      ctx.beginPath();
      points.forEach(([x, y], index) => ctx[index ? 'lineTo' : 'moveTo'](x + (random() - .5) * 2, y + (random() - .5) * 2));
      ctx.stroke();
    }
  }
  const point = (a, x, y, rotation = 0) => {
    const u = Math.cos(a) * x;
    const v = Math.sin(a) * y;
    return [center[0] + u * Math.cos(rotation) - v * Math.sin(rotation), center[1] + u * Math.sin(rotation) + v * Math.cos(rotation)];
  };
  const ring = (x, y, tilt) => Array.from({length: 97}, (_, n) => point(n / 96 * Math.PI * 2, x, y, tilt));
  sketch(ring(172, 172, 0), chalk, .52);
  sketch(ring(184, 184, 0), chalk, .25);
  sketch(ring(194, 74, -.52), accent, .69);
  sketch(ring(181, 57, .7), chalk, .32);
  sketch([[31, 217], [485, 217]], chalk, .22);
  sketch([[258, 16], [258, 422]], chalk, .22);
  sketch([[384, 128], [433, 89], [493, 89]], chalk, .48);
  sketch([[65, 338], [133, 338], [174, 306]], chalk, .48);
  for (let i = 0; i < 72; i += 1) {
    const angle = i / 72 * Math.PI * 2;
    sketch([point(angle, 174, 174), point(angle, i % 6 === 0 ? 193 : 180, i % 6 === 0 ? 193 : 180)], chalk, .4);
  }
  ctx.fillStyle = chalk;
  for (let i = 0; i < 900; i += 1) {
    const a = random() * Math.PI * 2;
    const r = 170 + random() * 18;
    const [x, y] = point(a, r, r);
    ctx.globalAlpha = random() * .21;
    ctx.fillRect(x, y, random() * 1.6, .7);
  }
  for (const [x, y] of [[111, 99], [413, 324], [389, 134], [78, 269], [445, 190], [154, 386]]) {
    sketch([[x - 5, y], [x + 5, y]], accent, .65);
    sketch([[x, y - 6], [x, y + 6]], chalk, .65);
  }
  ctx.globalAlpha = 1;
}

function selectMix(mix) {
  const chosen = mixButtons.some(button => button.dataset.mix === mix) ? mix : 'olive';
  root.dataset.mix = chosen;
  mixButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.mix === chosen)));
  try { localStorage.setItem('buddy-chalk-mix', chosen); } catch (_) { /* file previews may block storage */ }
  drawOrbit();
}
let saved;
try { saved = localStorage.getItem('buddy-chalk-mix'); } catch (_) { /* use the default */ }
selectMix(saved);
paletteToggle.addEventListener('click', () => {
  palettePanel.hidden = !palettePanel.hidden;
  paletteToggle.setAttribute('aria-expanded', String(!palettePanel.hidden));
  if (!palettePanel.hidden) mixButtons.find(button => button.getAttribute('aria-pressed') === 'true')?.focus();
});
mixButtons.forEach(button => button.addEventListener('click', () => selectMix(button.dataset.mix)));
const reducedMotion = matchMedia('(prefers-reduced-motion: reduce)');
let frame = 0;
let cursor;
addEventListener('pointermove', event => {
  if (reducedMotion.matches || event.pointerType === 'touch') return;
  cursor = event;
  if (frame) return;
  frame = requestAnimationFrame(() => {
    frame = 0;
    for (const creature of creatures) {
      const box = creature.getBoundingClientRect();
      const x = cursor.clientX - box.left - box.width / 2;
      const y = cursor.clientY - box.top - box.height / 2;
      const distance = Math.max(80, Math.hypot(x, y));
      const range = box.width * .09;
      creature.style.setProperty('--eye-x', `${x / distance * range}px`);
      creature.style.setProperty('--eye-y', `${y / distance * range}px`);
    }
  });
}, {passive: true});

const platformButtons = [...document.querySelectorAll('[data-platform]')];
function choosePlatform(platform, detected = false) {
  const isMac = platform === 'mac';
  platformButtons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.platform === platform)));
  document.querySelectorAll('[data-guide]').forEach(guide => { guide.hidden = guide.dataset.guide !== platform; });
  document.querySelector('#platform-suggestion').textContent = detected ? `We detected ${isMac ? 'a Mac' : 'Windows'}. You can choose either guide.` : '';
  document.querySelector('#hero-install').firstChild.textContent = isMac ? 'Mac setup ' : 'Windows setup ';
}
platformButtons.forEach(button => button.addEventListener('click', () => choosePlatform(button.dataset.platform)));
const platformName = navigator.userAgentData?.platform || navigator.platform || navigator.userAgent;
choosePlatform(/mac/i.test(platformName) ? 'mac' : 'windows', /mac|win/i.test(platformName));
const phoneToggle = document.querySelector('#phone-tutorial-toggle');
phoneToggle.addEventListener('click', () => {
  const tutorial = document.querySelector('#phone-tutorial');
  tutorial.hidden = !tutorial.hidden;
  phoneToggle.setAttribute('aria-expanded', String(!tutorial.hidden));
});

for (const control of document.querySelectorAll('button, .solid')) {
  control.addEventListener('pointerenter', event => {
    const bounds = control.getBoundingClientRect();
    control.style.setProperty('--paint-x', `${event.clientX - bounds.left}px`);
    control.style.setProperty('--paint-y', `${event.clientY - bounds.top}px`);
  });
}
