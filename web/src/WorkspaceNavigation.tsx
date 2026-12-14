interface Props {
  items: ReadonlyArray<{ label: string; hint: string }>;
  currentStep: number;
  onSelect: (step: number) => void;
  label: string;
}

// Pure rendering keeps the two product shells on the same navigation contract.
export function workspaceNavigation({ items, currentStep, onSelect, label }: Props) {
  return <nav aria-label={label}>{items.map((item, index) =>
    <button key={index} type="button" className={`step-nav nav ${currentStep === index ? 'is-active active' : ''}`}
      data-step={index} aria-controls={`step-${index}`} aria-current={currentStep === index ? 'step' : undefined}
      onClick={() => onSelect(index)}>
      <span className="step-number">{String(index + 1).padStart(2, '0')}</span>
      <span>{item.label}<small>{item.hint}</small></span>
    </button>)}</nav>;
}
