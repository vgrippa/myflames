// Build-time stand-in for the ELK layout (elkjs, EPL-2.0 OR GPL-3.0-or-later).
// The Database diagram pins Mermaid to the dagre layout through `secure` in
// mermaid-config.json, so ELK is never needed; vite.config.ts aliases elkjs and
// Mermaid's ELK layout adapter to this module so neither ships in ui_assets.
const MESSAGE = "The ELK layout is not included in myflames.";

export default class ELK {
  constructor() {
    throw new Error(MESSAGE);
  }
}

// Mermaid's layout loader calls render() on the module it imports.
export async function render(): Promise<never> {
  throw new Error(MESSAGE);
}
