// import-wizard overlay (deploy/docker/workspace-patches, #1488). Not upstream code.
// Adds two opt-in behaviours to Workspace's native form params:
//  * an input param with role "importFile" renders a file picker; the chosen
//    file is sent base64 inside the form's JSON body as
//    {"name", "size", "type", "data"} (the pinned Workspace forms post JSON
//    only and have no file input);
//  * a form param with role "includeWidgetParams" also sends the widget's
//    current params as `widget_params`, so a decision applies to the upload
//    selected in that widget.
// Forms without these roles are unchanged.
import { useState } from "react";
import { useFormContext } from "react-hook-form";

export const IMPORT_FILE_ROLE = "importFile";
export const WIDGET_PARAMS_ROLE = "includeWidgetParams";
/** Client-side guard only; the server enforces its own limit. */
export const MAX_IMPORT_BYTES = 10 * 1024 * 1024;
// .yaml/.yml: owner configuration templates (#1493).
const ACCEPT = ".csv,.xlsx,.zip,.pdf,.yaml,.yml";

type WithRoles = { roles?: string[]; paramName: string; label?: string };

export function isImportFileParam(param: WithRoles | undefined): boolean {
  return Array.isArray(param?.roles) && param.roles.includes(IMPORT_FILE_ROLE);
}

export function withWidgetParams(
  formDef: { roles?: string[] } | undefined,
  // biome-ignore lint/suspicious/noExplicitAny: Workspace widget state shape
  widget: any,
  data: Record<string, unknown>,
): Record<string, unknown> {
  if (!Array.isArray(formDef?.roles) || !formDef.roles.includes(WIDGET_PARAMS_ROLE)) {
    return data;
  }
  return { ...data, widget_params: { ...(widget?.storage?.params ?? {}) } };
}

function readAsBase64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onerror = () => reject(reader.error);
    reader.onload = () => {
      const url = String(reader.result ?? "");
      resolve(url.slice(url.indexOf(",") + 1));
    };
    reader.readAsDataURL(file);
  });
}

export function ImportFileInput(props: { inputParam: WithRoles }) {
  const { inputParam } = props;
  const form = useFormContext<Record<string, string | undefined>>();
  const [status, setStatus] = useState<string>("No file chosen");
  const id = `import-file-${inputParam.paramName}`;

  const onChange = async (event: React.ChangeEvent<HTMLInputElement>) => {
    const file = event.target.files?.[0];
    form.setValue(inputParam.paramName, undefined);
    if (!file) {
      setStatus("No file chosen");
      return;
    }
    if (file.size > MAX_IMPORT_BYTES) {
      setStatus(`Too large (${file.size} bytes; limit ${MAX_IMPORT_BYTES})`);
      event.target.value = "";
      return;
    }
    setStatus("Reading…");
    try {
      const data = await readAsBase64(file);
      form.setValue(
        inputParam.paramName,
        JSON.stringify({ name: file.name, size: file.size, type: file.type, data }),
      );
      setStatus(`${file.name} · ${file.size} bytes`);
    } catch {
      setStatus("Could not read the file");
    }
  };

  return (
    <div className="flex flex-col" data-import-file={inputParam.paramName}>
      <label className="obb-label" htmlFor={id}>
        {inputParam.label ?? inputParam.paramName}
      </label>
      <input
        id={id}
        type="file"
        accept={ACCEPT}
        className="body-xs-regular"
        onChange={onChange}
      />
      <span className="body-xs-regular mt-1 opacity-75" aria-live="polite">
        {status}
      </span>
    </div>
  );
}
