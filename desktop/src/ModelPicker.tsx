import { ChevronRight } from "lucide-react";
import type { ModelConfig } from "./types";
import { displayName, t } from "./i18n";

export default function ModelPicker({ config, label, disabled, select, openSettings }: {
  config?: ModelConfig; label: string; disabled: boolean;
  select: (value: string) => void; openSettings: () => void;
}) {
  if (!config?.connections?.some(connection => connection.models.length)) {
    return <button type="button" className="model-button" onClick={() => openSettings()}>
      {t("连接模型")}<ChevronRight size={12} />
    </button>;
  }
  const available = config.connections.some(connection =>
    connection.connectionId === config.connectionId && connection.models.includes(config.model));
  return <select className="model-picker" aria-label={label} disabled={disabled}
    title={`${config.connectionName || "API"} · ${config.model}`}
    value={JSON.stringify([config.connectionId, config.model])}
    onChange={event => select(event.target.value)}>
    {!available && <option disabled value={JSON.stringify([config.connectionId, config.model])}>
      {config.model || label}
    </option>}
    {config.connections.filter(connection => connection.models.length).map(connection => (
      <optgroup key={connection.connectionId} label={displayName(connection.connectionName)}>
        {connection.models.map(model => (
          <option key={model} value={JSON.stringify([connection.connectionId, model])}>{model}</option>
        ))}
      </optgroup>
    ))}
  </select>;
}
