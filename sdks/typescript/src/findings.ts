export type Severity = "ERROR" | "WARNING" | "INFO";

/** A message about the content of a document. The names are the same as in the Python SDK. */
export interface Finding {
  /** A rule of conformance/rules.json. */
  rule_id: string;
  severity: Severity;
  message: string;
  /** The line of the input, from 1. */
  line?: number;
}
