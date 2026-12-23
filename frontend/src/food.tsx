/** Little pictures for dishes: an emoji on a coloured plate, and the green / red mark every Indian menu carries. */
const PLATES: [RegExp, string][] = [
  [/biryani/i, "🍛"], [/noodle/i, "🍜"], [/dosa/i, "🥞"], [/idli|upma/i, "🍥"], [/medu vada/i, "🍩"], [/vada pav/i, "🍔"], [/pav bhaji/i, "🍞"],
  [/dabeli/i, "🥪"], [/roll/i, "🌯"], [/bhel|pani puri|chaat/i, "🥙"], [/brownie/i, "🍫"], [/chikki/i, "🥜"], [/gulab|rasmalai/i, "🍡"], [/custard/i, "🍮"],
  [/salad/i, "🥗"], [/khichdi|dal/i, "🥣"], [/prawn/i, "🍤"], [/crab/i, "🦀"], [/fish/i, "🐟"], [/rogan|mutton/i, "🍖"], [/chicken/i, "🍗"],
  [/chilli/i, "🌶️"], [/manchurian/i, "🧆"], [/paratha|bhature/i, "🫓"], [/thali/i, "🍱"], [/rice/i, "🍚"], [/paneer/i, "🧀"],
];
const TINTS = ["pink", "sun", "leaf", "sky", "plum"];

export function Plate({ name }: { name: string }) {
  const emoji = PLATES.find(([rx]) => rx.test(name))?.[1] ?? "🍽️";
  const tint = TINTS[[...name.replace(/\s*\(.*\)$/, "")].reduce((n, c) => n + c.charCodeAt(0), 0) % TINTS.length];
  return <span className={`plate ${tint}`} aria-hidden="true">{emoji}</span>;
}

export function VegMark({ type }: { type?: string }) {
  if (!type) return null;
  const label = type === "veg" ? "Vegetarian" : type === "nonveg" ? "Non-vegetarian" : "Contains egg";
  return <span className={`mark-veg ${type}`} role="img" aria-label={label} title={label} />;
}

/** One colour per person, the same everywhere they appear. */
export const personTint = (i: number) => TINTS[i % TINTS.length];
