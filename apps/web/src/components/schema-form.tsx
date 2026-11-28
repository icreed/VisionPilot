'use client';

import { Field, Input, Select, Toggle } from './ui';
import { humaniseKey } from '@/lib/format';
import type { JsonSchema } from '@/lib/types';

/**
 * Renders a config form from JSON Schema.
 *
 * This component is the payoff for the registry design. Preset and action config are
 * Zod schemas in `packages/presets` / `packages/actions`; the API serialises them to JSON
 * Schema; this renders them. So adding a preset or an action type ships a working
 * configuration UI with **no frontend change at all** — which is exactly the
 * extensibility the product needs for new detection rules and new trigger actions.
 *
 * It intentionally handles only the shapes our schemas actually produce: string, number,
 * boolean, enum, and arrays of scalars. Anything else falls through to a JSON textarea
 * rather than silently dropping the field, so a new schema construct is visible and
 * editable on day one and can get a first-class widget later.
 */

type Values = Record<string, unknown>;

export function SchemaForm({
  schema,
  values,
  onChange,
  errors,
  disabled,
}: {
  schema: JsonSchema;
  values: Values;
  onChange: (values: Values) => void;
  /** Field-keyed messages, as returned by the API's Zod validation pipe. */
  errors?: Record<string, string>;
  disabled?: boolean;
}) {
  const properties = schema.properties ?? {};
  const required = new Set(schema.required ?? []);

  const keys = Object.keys(properties);
  if (keys.length === 0) {
    return (
      <p className="text-sm text-slate-500">
        This option has nothing to configure.
      </p>
    );
  }

  return (
    <div className="space-y-4">
      {keys.map((key) => (
        <SchemaField
          key={key}
          name={key}
          schema={properties[key]!}
          value={values[key]}
          required={required.has(key)}
          error={errors?.[key]}
          disabled={disabled}
          onChange={(value) => onChange({ ...values, [key]: value })}
        />
      ))}
    </div>
  );
}

/** `X | null` arrives as anyOf [X, null]. Render X; an empty field then means "unset". */
function unwrapNullable(schema: JsonSchema): JsonSchema {
  if (!schema.anyOf) return schema;
  const rest = schema.anyOf.filter((entry) => entry.type !== 'null');
  if (rest.length !== 1) return schema;
  const { anyOf: _anyOf, ...outer } = schema;
  return { ...rest[0]!, ...outer };
}

function SchemaField({
  name,
  schema: rawSchema,
  value,
  required,
  error,
  disabled,
  onChange,
}: {
  name: string;
  schema: JsonSchema;
  value: unknown;
  required?: boolean;
  error?: string;
  disabled?: boolean;
  onChange: (value: unknown) => void;
}) {
  const schema = unwrapNullable(rawSchema);
  const label = humaniseKey(name);
  const hint = schema.description;

  // Enum first: it is a constrained string, so the check must precede the plain-string
  // branch or the select would never render.
  if (schema.enum && schema.enum.length > 0) {
    return (
      <Field label={label} hint={hint} error={error} required={required}>
        <Select
          value={String(value ?? schema.default ?? '')}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        >
          {schema.enum.map((option) => (
            <option key={String(option)} value={String(option)}>
              {humaniseKey(String(option))}
            </option>
          ))}
        </Select>
      </Field>
    );
  }

  if (schema.type === 'boolean') {
    return (
      <div className="flex items-start justify-between gap-4">
        <div>
          <p className="text-sm font-medium text-slate-800">{label}</p>
          {hint && <p className="mt-0.5 text-xs text-slate-500">{hint}</p>}
          {error && <p className="mt-0.5 text-xs text-red-600">{error}</p>}
        </div>
        <Toggle
          label={label}
          checked={Boolean(value ?? schema.default ?? false)}
          disabled={disabled}
          onChange={onChange}
        />
      </div>
    );
  }

  if (schema.type === 'number' || schema.type === 'integer') {
    const range =
      schema.minimum !== undefined && schema.maximum !== undefined
        ? `${schema.minimum} – ${schema.maximum}`
        : undefined;

    return (
      <Field
        label={label}
        hint={hint ?? (range ? `Allowed range: ${range}` : undefined)}
        error={error}
        required={required}
      >
        <Input
          type="number"
          inputMode="decimal"
          value={value === undefined || value === null ? '' : String(value)}
          min={schema.minimum}
          max={schema.maximum}
          step={schema.type === 'integer' ? 1 : 'any'}
          disabled={disabled}
          onChange={(event) => {
            const raw = event.target.value;
            // Empty means "unset", not 0 — coercing to 0 would silently turn a cleared
            // dwell time into an instant trigger.
            if (raw === '') {
              onChange(undefined);
              return;
            }
            const parsed = Number(raw);
            onChange(Number.isNaN(parsed) ? raw : parsed);
          }}
        />
      </Field>
    );
  }

  if (schema.type === 'array') {
    return (
      <ArrayField
        label={label}
        hint={hint}
        error={error}
        required={required}
        schema={schema}
        value={Array.isArray(value) ? value : []}
        disabled={disabled}
        onChange={onChange}
      />
    );
  }

  if (schema.type === 'string') {
    const isEmail = schema.format === 'email';
    return (
      <Field label={label} hint={hint} error={error} required={required}>
        <Input
          type={isEmail ? 'email' : 'text'}
          value={String(value ?? schema.default ?? '')}
          disabled={disabled}
          onChange={(event) => onChange(event.target.value)}
        />
      </Field>
    );
  }

  // Unknown construct. Surfaced as raw JSON rather than dropped, so the field stays
  // editable until it earns a dedicated widget.
  return (
    <Field
      label={label}
      hint={hint ?? 'Advanced field — edit as JSON'}
      error={error}
      required={required}
    >
      <textarea
        className="w-full rounded-md border border-slate-300 px-3 py-2 font-mono text-xs"
        rows={3}
        disabled={disabled}
        value={value === undefined ? '' : JSON.stringify(value, null, 2)}
        onChange={(event) => {
          try {
            onChange(JSON.parse(event.target.value));
          } catch {
            // Keep the raw text while the user is mid-edit; the API validates on save.
            onChange(event.target.value);
          }
        }}
      />
    </Field>
  );
}

/**
 * Editable list of scalars.
 *
 * Recipient lists are the main case — emails and phone numbers — and the requirement
 * from the brief is explicitly that a user can add several of them per action.
 */
function ArrayField({
  label,
  hint,
  error,
  required,
  schema,
  value,
  disabled,
  onChange,
}: {
  label: string;
  hint?: string;
  error?: string;
  required?: boolean;
  schema: JsonSchema;
  value: unknown[];
  disabled?: boolean;
  onChange: (value: unknown[]) => void;
}) {
  const itemSchema = schema.items ?? { type: 'string' };
  const isNumeric = itemSchema.type === 'number' || itemSchema.type === 'integer';
  const placeholder =
    itemSchema.format === 'email'
      ? 'name@example.com'
      : itemSchema.pattern?.includes('\\+')
        ? '+2348012345678'
        : undefined;

  const atMax = schema.maxItems !== undefined && value.length >= schema.maxItems;

  return (
    <Field label={label} hint={hint} error={error} required={required}>
      <div className="space-y-2">
        {value.map((entry, index) => (
          <div key={index} className="flex items-center gap-2">
            <Input
              type={isNumeric ? 'number' : itemSchema.format === 'email' ? 'email' : 'text'}
              value={String(entry ?? '')}
              placeholder={placeholder}
              disabled={disabled}
              onChange={(event) => {
                const next = [...value];
                next[index] = isNumeric
                  ? Number(event.target.value)
                  : event.target.value;
                onChange(next);
              }}
            />
            <button
              type="button"
              disabled={disabled}
              onClick={() => onChange(value.filter((_, i) => i !== index))}
              className="rounded p-2 text-slate-400 hover:bg-red-50 hover:text-red-600 disabled:opacity-40"
              aria-label={`Remove ${label} entry ${index + 1}`}
            >
              <svg viewBox="0 0 20 20" className="size-4" fill="currentColor">
                <path d="M6.3 5A1 1 0 0 0 5 6.3L8.6 10 5 13.7A1 1 0 0 0 6.3 15L10 11.4l3.7 3.6a1 1 0 0 0 1.3-1.3L11.4 10 15 6.3A1 1 0 0 0 13.7 5L10 8.6 6.3 5Z" />
              </svg>
            </button>
          </div>
        ))}

        <button
          type="button"
          disabled={disabled || atMax}
          onClick={() => onChange([...value, isNumeric ? 0 : ''])}
          className="text-sm font-medium text-blue-600 hover:text-blue-700 disabled:text-slate-400"
        >
          {atMax ? `Maximum ${schema.maxItems} reached` : `+ Add ${label.toLowerCase()}`}
        </button>
      </div>
    </Field>
  );
}
