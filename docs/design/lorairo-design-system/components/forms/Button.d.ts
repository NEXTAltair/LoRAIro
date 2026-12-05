import * as React from "react";

/**
 * @startingPoint section="Forms" subtitle="Button — default / primary / secondary / ghost" viewport="360x120"
 */
export interface ButtonProps extends React.ButtonHTMLAttributes<HTMLButtonElement> {
  /** Visual treatment. `primary` = accent fill (one per view), `secondary` = paper-shade fill for supporting actions, `default` = bordered, `ghost` = transparent toolbar button. `primary` / `secondary` mirror the Qt `DsButton` kinds. */
  variant?: "default" | "primary" | "secondary" | "ghost";
  /** `base` (4×12, `--pad-btn`) or compact `small` (3×10, 11px). */
  size?: "base" | "small";
  disabled?: boolean;
  children?: React.ReactNode;
}

/**
 * Primary text button for LoRAIro. Bordered card-fill by default; accent-filled
 * `primary` for the single main action per view; paper-shade `secondary` for supporting
 * actions next to it; `ghost` for low-emphasis toolbar actions.
 *
 * @startingPoint section="Forms" subtitle="Button — default / primary / secondary / ghost" viewport="360x120"
 */
export function Button(props: ButtonProps): React.ReactElement;
