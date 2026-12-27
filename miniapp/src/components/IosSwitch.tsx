export interface IosSwitchProps {
  label: string;
  checked: boolean;
  onToggle: () => void;
}

export function IosSwitch({ label, checked, onToggle }: IosSwitchProps) {
  return (
    <button
      type="button"
      role="switch"
      aria-checked={checked}
      className="ios-switch-control"
      onClick={onToggle}
    >
      <span className="ios-switch-label">{label}</span>
      <span className="ios-switch-track" aria-hidden="true">
        <span className="ios-switch-thumb" />
      </span>
    </button>
  );
}
