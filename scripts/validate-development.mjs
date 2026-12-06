import { readFileSync } from "node:fs";
import { normalizeDevelopmentDocument } from "./project-development.mjs";

const source = JSON.parse(readFileSync(new URL("../website/development.json", import.meta.url), "utf8"));
normalizeDevelopmentDocument(source);
