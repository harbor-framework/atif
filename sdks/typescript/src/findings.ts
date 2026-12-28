export type Severity = "ERROR" | "WARNING" | "INFO";

/** A message about the content of a document. The names are the same as in the Python SDK. */
export interface Finding {
  /** A rule of conformance/rules.json. */
  rule_id: string;
  severity: Severity;
  message: string;
  /** The line of the input, from 1. */
  line?: number;
  trajectory_id?: string;
  step_id?: number;
  action_id?: string;
  /** The place in the record, for example "step.content[0].type". */
  field_path?: string;
}
