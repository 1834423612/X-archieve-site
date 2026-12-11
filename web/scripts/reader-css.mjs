import { readFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import tailwind from "@tailwindcss/postcss";
import postcss from "postcss";

const input = fileURLToPath(new URL("../app/reader.css", import.meta.url));
const theme = await readFile(input, "utf8");
const css = theme
  .replace('@import "tailwindcss";', '@import "tailwindcss" source(none);')
  .replace('@source "../components";', '@source "../offline";');
const output = await postcss([tailwind({ optimize: true })]).process(css, { from: input });
process.stdout.write(output.css);
