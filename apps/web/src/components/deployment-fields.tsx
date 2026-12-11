import { Field, Panel } from "@/components/ui";
import type { DeploymentOut, ProviderOut } from "@/lib/control-api.types";
import { CAPABILITY_FIELDS } from "@/lib/deployment-form";

/**
 * The fields of a deployment, for registering one and for editing one.
 *
 * Each group says what the values are *for*: a price is what cost estimates and
 * cost limits are computed from, a capability is what a request is checked
 * against before it is sent, a region is what a region constraint relies on.
 * Nothing is prefilled with a guess; a blank field means "not declared".
 */
export function DeploymentFields({
  providers,
  deployment,
}: {
  providers: ProviderOut[];
  deployment?: DeploymentOut;
}) {
  const editing = deployment !== undefined;
  const latency = deployment?.latency_prior ?? null;
  const rate = deployment?.rate_card ?? null;
  const timeouts = deployment?.timeouts ?? {};

  return (
    <>
      <Panel
        title="Identity"
        description={
          editing
            ? "The provider account and name are fixed once a deployment exists."
            : "Which account serves it, what you call it, and the model name the provider expects."
        }
      >
        <div className="form-grid">
          <Field label="Provider account" htmlFor="provider_account_id">
            {editing ? (
              <>
                <input
                  id="provider_account_id"
                  value={deployment.provider_name}
                  readOnly
                  aria-readonly="true"
                />
                <input
                  type="hidden"
                  name="provider_account_id"
                  value={deployment.provider_account_id}
                />
              </>
            ) : (
              <select
                id="provider_account_id"
                name="provider_account_id"
                required
                defaultValue=""
              >
                <option value="" disabled>
                  Choose an account…
                </option>
                {providers.map((provider) => (
                  <option key={provider.id} value={provider.id}>
                    {provider.name} ({provider.vendor})
                  </option>
                ))}
              </select>
            )}
          </Field>
          <Field
            label="Name"
            htmlFor="name"
            hint="Unique in the organization. Project aliases point at it; clients never see it."
          >
            <input
              id="name"
              name="name"
              required
              maxLength={63}
              defaultValue={deployment?.name}
              readOnly={editing}
              aria-readonly={editing}
              pattern="[A-Za-z0-9][A-Za-z0-9._\-]*"
              title="Letters, digits, dot, underscore and hyphen"
              autoComplete="off"
            />
          </Field>
        </div>
        <Field
          label="Model"
          htmlFor="model_id"
          hint="The model identifier the provider expects in a request, for example gpt-4o-mini or llama3.2:latest. Changing it starts a new capability version."
        >
          <input
            id="model_id"
            name="model_id"
            required
            maxLength={200}
            defaultValue={deployment?.model_id}
            autoComplete="off"
            spellCheck={false}
          />
        </Field>
      </Panel>

      <Panel
        title="What it can do"
        description="A request is checked against these before it is sent, and a policy can require them. Anything left unticked is treated as unsupported, never assumed."
      >
        <fieldset className="field">
          <legend>Capabilities</legend>
          <div className="check-list">
            {CAPABILITY_FIELDS.map(([key, label]) => (
              <label key={key} className="check">
                <input
                  type="checkbox"
                  name={`cap_${key}`}
                  defaultChecked={
                    editing
                      ? Boolean(deployment.capabilities[key])
                      : key === "chat"
                  }
                />
                {label}
              </label>
            ))}
          </div>
        </fieldset>
        <div className="form-grid">
          <Field
            label="Context window (tokens)"
            htmlFor="context_window"
            hint="Requests longer than this are ruled out before routing. Empty means unknown."
          >
            <input
              id="context_window"
              name="context_window"
              inputMode="numeric"
              defaultValue={deployment?.context_window ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Output limit (tokens)"
            htmlFor="max_output_tokens"
            hint="The most it will generate. A request asking for more is ruled out. Empty means unknown."
          >
            <input
              id="max_output_tokens"
              name="max_output_tokens"
              inputMode="numeric"
              defaultValue={deployment?.max_output_tokens ?? ""}
              autoComplete="off"
            />
          </Field>
        </div>
      </Panel>

      <Panel
        title="Region"
        description="Where requests are processed. A region constraint in a policy can only rely on a region you mark as verified."
      >
        <div className="form-grid">
          <Field
            label="Region"
            htmlFor="region"
            hint="For example eu-west. Empty means unknown."
          >
            <input
              id="region"
              name="region"
              maxLength={32}
              defaultValue={deployment?.region ?? ""}
              autoComplete="off"
            />
          </Field>
          <div className="field">
            <label className="check">
              <input
                type="checkbox"
                name="region_verified"
                defaultChecked={deployment?.region_verified ?? false}
              />
              I have confirmed the provider processes requests in this region
            </label>
          </div>
        </div>
      </Panel>

      <Panel
        title="Price"
        description="What cost estimates and cost limits are computed from, per million tokens in US dollars. Without a price, any policy that rejects unknown prices (the default) rules this deployment out."
      >
        <div className="form-grid">
          <Field label="Input, per million tokens ($)" htmlFor="price_input">
            <input
              id="price_input"
              name="price_input"
              inputMode="decimal"
              defaultValue={rate?.input_per_million ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field label="Output, per million tokens ($)" htmlFor="price_output">
            <input
              id="price_output"
              name="price_output"
              inputMode="decimal"
              defaultValue={rate?.output_per_million ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Where the price comes from"
            htmlFor="price_source"
            hint="Shown next to every estimate that uses it."
          >
            <select
              id="price_source"
              name="price_source"
              defaultValue={rate?.source ?? "admin_declared"}
            >
              <option value="admin_declared">Entered by me</option>
              <option value="provider_list_price">
                The provider&apos;s list price
              </option>
            </select>
          </Field>
          <div className="field">
            <label className="check">
              <input
                type="checkbox"
                name="price_verified"
                defaultChecked={rate?.verified ?? false}
              />
              I have checked this against the provider&apos;s published price
            </label>
          </div>
        </div>
        {editing ? (
          <p className="hint">
            Changing a price adds an entry to this deployment&apos;s price
            history and applies from today. Leaving both prices empty keeps the
            current one.
          </p>
        ) : null}
      </Panel>

      <Panel
        title="Expected speed and reliability"
        description="Starting estimates for the router, used until Tenax has measured this deployment itself; routing explanations label them as declared. A policy that weighs speed or reliability rules a deployment out while it has no figure to weigh."
      >
        <div className="form-grid">
          <Field label="Time to first byte (ms)" htmlFor="latency_ttfb_ms">
            <input
              id="latency_ttfb_ms"
              name="latency_ttfb_ms"
              inputMode="numeric"
              defaultValue={latency ? String(latency.ttfb_ms ?? "") : ""}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Time per output token (ms)"
            htmlFor="latency_ms_per_token"
            hint="Predicted duration = first byte + this × output tokens."
          >
            <input
              id="latency_ms_per_token"
              name="latency_ms_per_token"
              inputMode="decimal"
              defaultValue={
                latency ? String(latency.ms_per_output_token ?? "") : ""
              }
              autoComplete="off"
            />
          </Field>
          <Field
            label="Reliability (0 to 1)"
            htmlFor="reliability"
            hint="The share of requests you expect to succeed, for example 0.97."
          >
            <input
              id="reliability"
              name="reliability"
              inputMode="decimal"
              defaultValue={deployment?.reliability_prior ?? ""}
              autoComplete="off"
            />
          </Field>
          <div className="field">
            <label className="check">
              <input
                type="checkbox"
                name="latency_verified"
                defaultChecked={Boolean(latency?.verified)}
              />
              The speed figures come from a measurement I made
            </label>
          </div>
        </div>
      </Panel>

      <Panel
        title="Timeouts"
        description="Optional, in seconds. Empty uses the gateway's defaults. The connect timeout must be shorter than the first-byte timeout, which cannot exceed the request deadline."
      >
        <div className="form-grid">
          <Field label="Connect" htmlFor="timeout_connect">
            <input
              id="timeout_connect"
              name="timeout_connect"
              inputMode="decimal"
              defaultValue={timeouts.connect_seconds ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field label="First byte" htmlFor="timeout_first_byte">
            <input
              id="timeout_first_byte"
              name="timeout_first_byte"
              inputMode="decimal"
              defaultValue={timeouts.first_byte_seconds ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field label="Stream idle" htmlFor="timeout_stream_idle">
            <input
              id="timeout_stream_idle"
              name="timeout_stream_idle"
              inputMode="decimal"
              defaultValue={timeouts.stream_idle_seconds ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field label="Request deadline" htmlFor="timeout_deadline">
            <input
              id="timeout_deadline"
              name="timeout_deadline"
              inputMode="decimal"
              defaultValue={timeouts.request_deadline_seconds ?? ""}
              autoComplete="off"
            />
          </Field>
        </div>
      </Panel>

      <Panel
        title="Capacity"
        description="Optional. The gateway holds every gateway instance together to these limits; a deployment that is full is skipped for the next eligible one, never queued. Empty concurrency uses the gateway's default ceiling; an empty rate limit means none is enforced here."
      >
        <div className="form-grid">
          <Field
            label="Concurrent calls"
            htmlFor="max_concurrency"
            hint="Calls in flight at once, across every gateway."
          >
            <input
              id="max_concurrency"
              name="max_concurrency"
              inputMode="numeric"
              defaultValue={deployment?.max_concurrency ?? ""}
              autoComplete="off"
            />
          </Field>
          <Field
            label="Requests per minute"
            htmlFor="rate_limit_rpm"
            hint="The provider's limit for this deployment, if you know it."
          >
            <input
              id="rate_limit_rpm"
              name="rate_limit_rpm"
              inputMode="numeric"
              defaultValue={deployment?.rate_limit_rpm ?? ""}
              autoComplete="off"
            />
          </Field>
        </div>
      </Panel>
    </>
  );
}
