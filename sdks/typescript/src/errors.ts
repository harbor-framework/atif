/** Base class of all errors of this SDK. */
export class AtifError extends Error {
  override name = "AtifError";
}

/** A record or a document cannot be decoded. */
export class AtifDecodeError extends AtifError {
  override name = "AtifDecodeError";
  /** The line of the input, from 1. */
  readonly line: number;

  constructor(message: string, line: number, options?: ErrorOptions) {
    super(`line ${line}: ${message}`, options);
    this.line = line;
  }
}

/** The input is not an ATIF document that this SDK can read, for example a zstd archive. */
export class UnsupportedFormatError extends AtifError {
  override name = "UnsupportedFormatError";
}

/** The document has another major version of ATIF. */
export class UnsupportedVersionError extends AtifError {
  override name = "UnsupportedVersionError";
  readonly schemaVersion: string;

  constructor(schemaVersion: string) {
    super(`Unsupported schema_version ${JSON.stringify(schemaVersion)}: expected ATIF-v2.x`);
    this.schemaVersion = schemaVersion;
  }
}

/** The input is larger than one of the {@link ReadLimits}. */
export class LimitExceededError extends AtifError {
  override name = "LimitExceededError";
}

/** A record cannot be written as ATIF without a loss. */
export class AtifEncodeError extends AtifError {
  override name = "AtifEncodeError";
}
