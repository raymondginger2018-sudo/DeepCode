import { accentColor } from "../../core/theme";
import React, { useEffect, useState } from "react";
import { useInput } from "ink";
import DropdownMenu from "../DropdownMenu";
import SaveScopeSelector from "../SaveScopeSelector";
import {
  getDefaultSettingsTarget,
  type ModelConfigSelection,
  type ReasoningEffort,
  type SettingsTarget,
} from "@vegamo/deepcode-core";

type ModelStep = "model" | "sf" | "sc" | "xm" | "ol" | "thinking";

/** Sub-steps that show a provider-specific model list. */
type SubmenuStep = "sf" | "sc" | "xm" | "ol";

type ThinkingModeOption = {
  label: string;
  thinkingEnabled: boolean;
  reasoningEffort?: ReasoningEffort;
};

/** Thinking controls a backend declares for one model (kernel `model/list`). */
export type ModelReasoningOption = {
  supportedEfforts: string[];
  defaultEffort?: string;
  defaultEnabled: boolean;
  mandatory?: boolean;
  supportsSummary?: boolean;
};

/** A selectable model plus the provider block it must activate (see `provider.providers`). */
export type ModelCommandOption = {
  model: string;
  /** Display name; falls back to `model` when omitted. */
  label?: string;
  /** `provider.active` value to write; undefined keeps the current provider. */
  provider?: string;
  /** Declared input types (`["text","image"]`); absent means no claim. */
  inputModalities?: string[];
  /** Declared thinking controls; `null` means the model has no thinking mode. */
  reasoning?: ModelReasoningOption | null;
};

/**
 * Fallback roster for a backend that does not enumerate models. Kept to the
 * ids the vendor currently advertises (`GET /models`, read 2026-11-30);
 * `deepseek-v4-flash` and `deepseek-v4-flash-vision-exp` are retired aliases.
 */
export const MODEL_COMMAND_MODELS = ["deepseek-flash", "deepseek-v4-pro"] as const;

/** Static fallback rows, used when the kernel sends no catalog. */
const FALLBACK_MODELS: ModelCommandOption[] = MODEL_COMMAND_MODELS.map((model) => ({
  model,
  provider: "deepseek",
}));

/** Entry that opens the SiliconFlow (硅基流动) submenu. */
export const SF_MODEL_ENTRY: ModelCommandOption = { model: "/SF-MODEL", label: "/SF-MODEL" };
/** Entry that opens the SCNET submenu. */
export const SC_MODEL_ENTRY: ModelCommandOption = { model: "/SC-MODEL", label: "/SC-MODEL" };
/** Entry that opens the Xiaomi MiMo (小米) submenu. */
export const XM_MODEL_ENTRY: ModelCommandOption = { model: "/XM-MODEL", label: "/XM-MODEL" };
/** Entry that opens the Local Ollama submenu (gptoss-patch-20261109). */
export const OL_MODEL_ENTRY: ModelCommandOption = { model: "/OL-MODEL", label: "/OL-MODEL" };

/** SiliconFlow (硅基流动) models, keyed by `provider.providers.siliconflow`. */
export const SF_MODELS: ModelCommandOption[] = [
  { model: "deepseek-ai/DeepSeek-V4-Flash", label: "DeepSeek-V4-Flash", provider: "siliconflow" },
  { model: "deepseek-ai/DeepSeek-V3.2", label: "DeepSeek-V3.2", provider: "siliconflow" },
  { model: "zai-org/GLM-5.2", label: "GLM-5.2", provider: "siliconflow" },
];

/** SCNET (国家超算互联网) models, keyed by `provider.providers.scnet`. */
export const SC_MODELS: ModelCommandOption[] = [
  { model: "GLM-5.2", label: "GLM-5.2", provider: "scnet" },
  { model: "DeepSeek-V4-Flash", label: "DeepSeek-V4-Flash", provider: "scnet" },
  { model: "DeepSeek-V4-Pro", label: "DeepSeek-V4-Pro", provider: "scnet" },
  { model: "Kimi-K3", label: "Kimi-K3", provider: "scnet" },
  { model: "Qwen3.8-Max", label: "Qwen3.8-Max", provider: "scnet" },
];

/** Xiaomi MiMo (小米) models, keyed by `provider.providers.xiaomi`. */
export const XM_MODELS: ModelCommandOption[] = [
  { model: "mimo-v2.6-pro", label: "MiMo-V2.6-Pro", provider: "xiaomi" },
  { model: "mimo-v2.6-flash", label: "MiMo-V2.6-Flash", provider: "xiaomi" },
  { model: "mimo-v2.5-pro", label: "MiMo-V2.5-Pro", provider: "xiaomi" },
  { model: "mimo-v2.5", label: "MiMo-V2.5", provider: "xiaomi" },
];

/** Local Ollama models, keyed by `provider.providers.ollama` (gptoss-patch-20261109). */
export const OL_MODELS: ModelCommandOption[] = [
  { model: "gpt-oss:20b", label: "GPT-OSS-20B", provider: "ollama" },
];

/** Submenu metadata: entry row in the model list + the list it opens. */
const SUBMENUS: {
  step: SubmenuStep;
  entry: ModelCommandOption;
  models: ModelCommandOption[];
  title: string;
  /** Description of the entry row shown in the "/model" list. */
  entryDescription: string;
  /** Description of every row inside the submenu. */
  itemDescription: string;
}[] = [
  {
    step: "sf",
    entry: SF_MODEL_ENTRY,
    models: SF_MODELS,
    title: "SiliconFlow (硅基流动) Models",
    entryDescription: "SiliconFlow (硅基流动) models",
    itemDescription: "SiliconFlow (硅基流动)",
  },
  {
    step: "sc",
    entry: SC_MODEL_ENTRY,
    models: SC_MODELS,
    title: "SCNET Models",
    entryDescription: "SCNET models",
    itemDescription: "SCNET",
  },
  {
    step: "xm",
    entry: XM_MODEL_ENTRY,
    models: XM_MODELS,
    title: "Xiaomi MiMo (小米) Models",
    entryDescription: "Xiaomi MiMo (小米) models",
    itemDescription: "Xiaomi MiMo (小米)",
  },
  {
    step: "ol",
    entry: OL_MODEL_ENTRY,
    models: OL_MODELS,
    title: "Local Ollama Models",
    entryDescription: "Local Ollama models (gpt-oss:20b)",
    itemDescription: "Ollama",
  },
];

export const MODEL_COMMAND_THINKING_OPTIONS: ThinkingModeOption[] = [
  { label: "Thinking mode [max]", thinkingEnabled: true, reasoningEffort: "max" },
  { label: "Thinking mode [high]", thinkingEnabled: true, reasoningEffort: "high" },
  { label: "Thinking mode [low]", thinkingEnabled: true, reasoningEffort: "low" },
  { label: "No thinking", thinkingEnabled: false },
];

/** UI-supported effort levels, strongest first. */
const EFFORT_ORDER: ReasoningEffort[] = ["max", "high", "low"];

/**
 * The thinking rows for one model. A backend that declares its ladder
 * (`supportedEfforts`) drives the menu; an absent declaration keeps the
 * historic static list, and `reasoning: null` (the model has no thinking
 * mode at all) leaves only "No thinking".
 */
export function thinkingOptionsFor(entry?: ModelCommandOption): ThinkingModeOption[] {
  if (entry?.reasoning === null) {
    return [{ label: "No thinking", thinkingEnabled: false }];
  }
  const reasoning = entry?.reasoning;
  if (!reasoning) {
    return MODEL_COMMAND_THINKING_OPTIONS;
  }
  let efforts = EFFORT_ORDER.filter((effort) => reasoning.supportedEfforts.includes(effort));
  if (efforts.length === 0 && reasoning.defaultEnabled) {
    const preferred = EFFORT_ORDER.find((effort) => effort === reasoning.defaultEffort);
    efforts = [preferred ?? "high"];
  }
  const options: ThinkingModeOption[] = efforts.map((effort) => ({
    label: `Thinking mode [${effort}]`,
    thinkingEnabled: true,
    reasoningEffort: effort,
  }));
  if (!reasoning.mandatory) {
    options.push({ label: "No thinking", thinkingEnabled: false });
  }
  return options.length > 0 ? options : [{ label: "No thinking", thinkingEnabled: false }];
}

function getThinkingOptionIndex(
  config: Pick<ModelConfigSelection, "thinkingEnabled" | "reasoningEffort">,
  options: ThinkingModeOption[] = MODEL_COMMAND_THINKING_OPTIONS
): number {
  const index = options.findIndex((option) => {
    if (!config.thinkingEnabled) {
      return !option.thinkingEnabled;
    }
    return option.thinkingEnabled && option.reasoningEffort === config.reasoningEffort;
  });
  return index >= 0 ? index : 0;
}

function modelLabel(entry: ModelCommandOption): string {
  if (entry.label) return entry.label;
  return entry.model === "deepseek-flash" ? "deepseek-flash (V4.1 Flash)" : entry.model;
}

function modelDescription(entry: ModelCommandOption, currentModel: string): string {
  const parts: string[] = [];
  if (entry.model === currentModel) parts.push("current model");
  if (entry.inputModalities && !entry.inputModalities.includes("image")) {
    parts.push("text only · images rejected");
  }
  if (entry.reasoning === null) {
    parts.push("no thinking mode");
  } else if (entry.reasoning) {
    const efforts = EFFORT_ORDER.filter((effort) =>
      entry.reasoning!.supportedEfforts.includes(effort)
    );
    parts.push(efforts.length ? `thinking: ${efforts.join("/")}` : "thinking on/off");
  }
  return parts.join(" · ");
}

function isSubmenuStep(step: ModelStep | null): step is SubmenuStep {
  return step === "sf" || step === "sc" || step === "xm" || step === "ol";
}

function submenuFor(step: ModelStep): (typeof SUBMENUS)[number] | undefined {
  return SUBMENUS.find((submenu) => submenu.step === step);
}

/** Number of selectable rows for a step ("model" also holds the submenu entries). */
function countOptions(
  step: ModelStep,
  models: ModelCommandOption[],
  thinkingOptions: ThinkingModeOption[]
): number {
  if (step === "model") {
    return models.length + SUBMENUS.length;
  }
  const submenu = submenuFor(step);
  return submenu ? submenu.models.length : thinkingOptions.length;
}

type Props = {
  open: boolean;
  projectRoot: string;
  modelConfig: ModelConfigSelection;
  width: number;
  /** Kernel-declared roster; omitted/failed discovery keeps the static list. */
  modelOptions?: ModelCommandOption[];
  onClose: () => void;
  onModelConfigChange: (selection: ModelConfigSelection, target: SettingsTarget) => string | Promise<string>;
  onStatusMessage?: (message: string | null) => void;
};

const ModelsDropdown: React.FC<Props> = ({
  open,
  projectRoot,
  modelConfig,
  width,
  modelOptions,
  onClose,
  onModelConfigChange,
  onStatusMessage,
}) => {
  const models = modelOptions && modelOptions.length > 0 ? modelOptions : FALLBACK_MODELS;
  const [step, setStep] = useState<ModelStep | null>(null);
  const [activeIndex, setActiveIndex] = useState(0);
  const [pendingModel, setPendingModel] = useState<string | null>(null);
  const [target, setTarget] = useState<SettingsTarget>("user");
  const [pendingProvider, setPendingProvider] = useState<string | undefined>(undefined);

  const pendingEntry = models.find((entry) => entry.model === pendingModel);
  const thinkingOptions = thinkingOptionsFor(pendingEntry ?? models.find((entry) => entry.model === modelConfig.model));

  // Initialize state when opened
  useEffect(() => {
    if (open) {
      const currentIndex = [...models, ...SUBMENUS.map((submenu) => submenu.entry)].findIndex(
        (entry) => entry.model === modelConfig.model
      );
      setPendingModel(null);
      setTarget(getDefaultSettingsTarget(projectRoot));
      setPendingProvider(undefined);
      setStep("model");
      setActiveIndex(currentIndex >= 0 ? currentIndex : 0);
    } else {
      setStep(null);
    }
  }, [open, modelConfig.model, projectRoot, models]);

  // Validate activeIndex bounds
  useEffect(() => {
    if (!step) {
      return;
    }
    const optionCount = countOptions(step, models, thinkingOptions);
    if (activeIndex >= optionCount) {
      setActiveIndex(Math.max(0, optionCount - 1));
    }
  }, [activeIndex, step, models, thinkingOptions]);

  function pickModelOption(entry: ModelCommandOption): void {
    setPendingModel(entry.model ?? modelConfig.model);
    setPendingProvider(entry.provider);
    setStep("thinking");
    setActiveIndex(getThinkingOptionIndex(modelConfig, thinkingOptionsFor(entry)));
  }

  function selectItem(): void {
    if (!step) {
      return;
    }
    if (step === "model") {
      if (activeIndex >= models.length) {
        const submenu = SUBMENUS[activeIndex - models.length];
        setPendingModel(null);
        setPendingProvider(undefined);
        setStep(submenu ? submenu.step : "sf");
        setActiveIndex(0);
        return;
      }
      pickModelOption(models[activeIndex] ?? FALLBACK_MODELS[0]!);
      return;
    }

    if (isSubmenuStep(step)) {
      const submenu = submenuFor(step);
      pickModelOption(submenu?.models[activeIndex] ?? { model: modelConfig.model, provider: submenu?.entry.provider });
      return;
    }

    const option = thinkingOptions[activeIndex] ?? thinkingOptions[0]!;
    const selection: ModelConfigSelection = {
      model: pendingModel ?? modelConfig.model,
      provider: pendingProvider,
      thinkingEnabled: option.thinkingEnabled,
      reasoningEffort: option.reasoningEffort ?? modelConfig.reasoningEffort,
    };
    onClose();
    Promise.resolve()
      .then(() => onModelConfigChange(selection, target))
      .then((message) => {
        if (message) {
          onStatusMessage?.(message);
        }
      })
      .catch((error) => {
        const msg = error instanceof Error ? error.message : String(error);
        onStatusMessage?.(`Failed to update model settings: ${msg}`);
      });
  }

  useInput(
    (input, key) => {
      if (!step) {
        return;
      }

      const optionCount = countOptions(step, models, thinkingOptions);

      if (step === "thinking" && !key.ctrl && !key.meta && !key.shift && (key.leftArrow || key.rightArrow)) {
        setTarget(key.leftArrow ? "user" : "project");
        return;
      }
      if (key.leftArrow && isSubmenuStep(step)) {
        setStep("model");
        setActiveIndex(
          Math.max(
            0,
            models.findIndex((entry) => entry.model === modelConfig.model)
          )
        );
        return;
      }
      if (key.upArrow) {
        setActiveIndex((idx) => (idx - 1 + optionCount) % optionCount);
        return;
      }
      if (key.downArrow) {
        setActiveIndex((idx) => (idx + 1) % optionCount);
        return;
      }
      if ((input === " " && !key.ctrl && !key.meta) || (key.return && !key.shift && !key.meta)) {
        selectItem();
        return;
      }
      if (key.tab || key.escape) {
        onClose();
        return;
      }
    },
    { isActive: open }
  );

  if (!open || !step) {
    return null;
  }

  const submenu = submenuFor(step);
  const items =
    step === "model"
      ? [
          ...models.map((entry) => ({
            key: entry.model,
            label: modelLabel(entry),
            description: modelDescription(entry, modelConfig.model),
            selected: entry.model === (pendingModel ?? modelConfig.model),
          })),
          ...SUBMENUS.map(({ entry, entryDescription }) => ({
            key: entry.model,
            label: entry.label ?? entry.model,
            description: entryDescription,
            selected: false,
          })),
        ]
      : submenu
        ? submenu.models.map((option) => ({
            key: option.model,
            label: option.label ?? option.model,
            description: submenu.itemDescription,
            selected: option.model === (pendingModel ?? modelConfig.model),
          }))
        : thinkingOptions.map((option, i) => ({
            key: option.label,
            label: option.label,
            description: option.thinkingEnabled ? `reasoningEffort: ${option.reasoningEffort}` : "thinking disabled",
            selected: getThinkingOptionIndex(modelConfig, thinkingOptions) === i,
          }));

  return (
    <DropdownMenu
      width={width}
      title={submenu ? submenu.title : step === "model" ? "Select Model" : "Select Thinking Mode"}
      helpText={
        step === "model"
          ? "Space/Enter select model · Esc to cancel"
          : submenu
            ? "Space/Enter select model · ← back · Esc to cancel"
            : "Space/Enter apply · Esc to cancel"
      }
      items={items}
      activeIndex={activeIndex}
      activeColor={accentColor()}
      maxVisible={6}
      footer={step === "thinking" ? <SaveScopeSelector target={target} /> : undefined}
    />
  );
};

export { getThinkingOptionIndex };
export default ModelsDropdown;
