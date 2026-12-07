// Appearance sheet wiring. The four controls — theme, colour scheme, font
// size, density — and the logic behind them belong to the pinned kit copy in
// yom-ds/appearance.js; this file is only the dialog around it. It writes the
// same 'yom-appearance' key the YOM app uses, so one choice covers every tool
// served from this origin (DESIGN-YOM-DESIGN-SYSTEM §1).

import * as look from './yom-ds/appearance.js';

// The Conference UI has no machine identity to offer, so it follows the global
// default and never writes a per-machine override.
const MACHINE = '';

const dlg = document.getElementById('dlg-appearance');
const form = document.getElementById('appearance-form');
const fontOut = document.getElementById('font-out');

function checked(name) {
  const el = form.querySelector(`input[name="${name}"]:checked`);
  return el ? el.value : undefined;
}

function fill() {
  const a = look.effective(MACHINE);
  form.theme.value = a.theme;
  form.font.value = a.font;
  fontOut.textContent = `${a.font} px`;
  for (const r of form.querySelectorAll('input[name="density"]')) r.checked = r.value === a.density;
  for (const r of form.querySelectorAll('input[name="scheme"]')) r.checked = r.value === a.scheme;
}

function onInput() {
  const values = {
    theme: form.theme.value,
    scheme: checked('scheme'),
    density: checked('density'),
    font: parseInt(form.font.value, 10),
  };
  fontOut.textContent = `${values.font} px`;
  look.set('default', MACHINE, values);
  look.apply(look.effective(MACHINE));
}

document.getElementById('btn-appearance').addEventListener('click', () => {
  fill();
  dlg.showModal();
});
form.addEventListener('input', onInput);

// boot.js applied the saved look before first paint. Re-apply from the kit so
// the page and the sheet cannot disagree about what is current.
look.apply(look.effective(MACHINE));
