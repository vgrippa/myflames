// Types of the OS and eBPF collection endpoints (SPEC 5.3 / 5.5):
// host-1.0 (host_metrics.py), the host family (host_rules.py), the
// recordings readiness and catalog (ebpf_catalog.py, remote_trace.py), and a
// collection with its OS time series and parsed recording results. Server and
// host text is untrusted: the views render it as text only.

/** A value that could not be read is null (host-1.0). */
export type Num = number | null;

/** OS statistics sections accepted by take_sample and /api/remote/trace/plan. */
export const OS_SECTIONS = ["cpu", "memory", "pressure", "disks", "network", "threads"] as const;
export type OsSection = (typeof OS_SECTIONS)[number];

export type HostSudo = {
  status: "allowed" | "denied" | "missing" | "unknown" | string;
  detail: string;
  sudoers_line: string | null;
  /** Below bpftrace 0.20 under sudo: whether sudoers keeps the bpftrace settings (env_keep). */
  env_keep?: "present" | "missing" | "unknown" | "not_needed" | string;
  /** The sudoers Defaults line to add when env_keep is not confirmed. */
  defaults_line?: string | null;
};
export type HostEbpf = {
  bpftrace: { path: string | null; version: string | null } | null;
  btf: boolean | null;
  lockdown: string | null;
  unprivileged_bpf_disabled: Num;
  perf_event_paranoid: Num;
  kptr_restrict: Num;
  sudo: HostSudo;
  root_login: boolean;
  install_command: string | null;
};

export type HostPressure = { some_avg10: Num; some_pct: Num; full_avg10?: Num; full_pct: Num };
export type HostThread = {
  tid: number;
  name: string;
  cpu_pct: Num;
  voluntary_switches_per_s: Num;
  involuntary_switches_per_s: Num;
  major_faults: Num;
};
export type HostDisk = {
  device: string;
  partition: string | null;
  mount: string | null;
  fs_type: string | null;
  mount_options: string | null;
  roles: string[];
  reads_per_s: Num;
  writes_per_s: Num;
  read_kib_per_s: Num;
  write_kib_per_s: Num;
  read_await_ms: Num;
  write_await_ms: Num;
  util_pct: Num;
  queue_depth: Num;
  scheduler: string | null;
  rotational: boolean | null;
  read_ahead_kb: Num;
  write_cache: string | null;
  total_bytes: Num;
  free_bytes: Num;
  free_inodes: Num;
};

/** host-1.0, two samples of the host over interval_s (null: one sample only, so no rates). */
export type HostReport = {
  schema: "host-1.0";
  read_at: string;
  interval_s: Num;
  /** Selected OS sections when collected as part of a partial collection. */
  sections?: OsSection[];
  host: {
    hostname: string;
    kernel: string;
    os: { id: string | null; version_id: string | null; pretty_name: string | null };
    cpus: Num;
    mem_total_bytes: Num;
    uptime_s: Num;
    clock_ticks_per_s: Num;
  };
  mysqld: {
    pid: number;
    start_ticks: Num;
    comm: string;
    threads: Num;
    threads_truncated: boolean;
    rss_anon_bytes: Num;
    rss_file_bytes: Num;
    swap_bytes: Num;
    oom_score_adj: Num;
    cgroup: string | null;
    limits: Record<string, { soft: Num; hard: Num }>;
  } | null;
  cpu: {
    user_pct: Num; nice_pct: Num; system_pct: Num; idle_pct: Num; iowait_pct: Num; irq_pct: Num;
    softirq_pct: Num; steal_pct: Num; context_switches_per_s: Num; procs_running: Num; procs_blocked: Num;
    loadavg: Num[] | null;
  };
  pressure: { cpu: HostPressure | null; memory: HostPressure | null; io: HostPressure | null };
  memory: {
    total_bytes: Num; available_bytes: Num; swap_total_bytes: Num; swap_free_bytes: Num;
    swap_in_per_s: Num; swap_out_per_s: Num; major_faults_per_s: Num;
    thp: { enabled: string | null; defrag: string | null };
  };
  threads: HostThread[];
  threads_by_name: { name: string; threads: number; cpu_pct: Num }[];
  cgroup: {
    path: string | null;
    version: number | null;
    cpu: { periods_per_s: Num; throttled_periods_per_s: Num; throttled_ms_per_s: Num; max: Num | string };
    memory: {
      current_bytes: Num; max_bytes: Num; high_bytes: Num;
      events: { oom: Num; oom_kill: Num; max: Num; high: Num };
    };
  } | null;
  disks: HostDisk[];
  network: {
    listen_overflows: Num; listen_drops: Num; retrans_segs_per_s: Num; out_segs_per_s: Num; retrans_pct: Num;
    listen: { port: Num; queue: Num; backlog_limit: Num };
  };
  kernel: Record<string, Num>;
  ebpf: HostEbpf | null;
  unreadable: { path: string; reason: string }[];
  notes: string[];
};

/** The host family from host_rules.host_family (health diagnostic shape). */
export type HostFamily = {
  family: "host";
  status: "ok" | "watch" | "problem" | "info" | "unknown";
  diagnostics: import("./api").HealthDiagnostic[];
  metrics: unknown[];
};

export type CatalogOption =
  | { min: number; max: number; default: number }
  | { type: "bool"; required?: boolean };
export type CatalogKind = "stacks" | "histogram" | "table" | "events";
export type CatalogOverhead = "low" | "medium" | "high";
export type CatalogEntry = {
  id: string;
  title: string;
  question: string;
  /** What the recording cannot see, or how it groups. */
  scope: string | null;
  kind: CatalogKind;
  overhead: CatalogOverhead;
  /** Null in static /api/remote/trace/list before the host is checked. */
  enabled: boolean | null;
  why_not: string | null;
  options: Record<string, CatalogOption>;
};

/** Why Host and OS/eBPF cannot read: the Remote management link is not proved. */
export type HostGateState = "no_link" | "invalid_link" | "ssh_error" | "not_proved" | "not_ready" | string;

export type TraceReadiness = {
  state: "ready" | HostGateState;
  reason: string | null;
  proof: { status: string; pid: number | null; unit: string | null } | null;
  ssh: { connection_id: string; user: string; root: boolean } | null;
  ebpf: HostEbpf | null;
  /** ISO time until which the host is busy with a recording, or null. */
  busy_until: string | null;
  catalog: CatalogEntry[];
};

/** /api/remote/host: host is null when the link is not proved (the gate). */
export type HostResponse = {
  host: HostReport | null;
  family: HostFamily | null;
  readiness: TraceReadiness | null;
};

export type TracePlanRequest = {
  os: OsSection[];
  recordings: { catalog_id: string; options: Record<string, number | boolean> }[];
  limit_s: number;
  interval_s: number;
};

export type TracePlanRecording = {
  catalog_id: string;
  title: string;
  /** The bpftrace program text that will run, exactly. */
  program: string;
  /** The exact command line on the host. */
  command: string | string[];
  seconds: number;
  kill_budget_s: number;
  overhead: CatalogOverhead;
  early_stop: boolean;
  /** A caveat about this item (for example sudoers env_keep not confirmed). */
  note?: string | null;
};

export type TracePlan = {
  token: string;
  os: OsSection[];
  limit_s: number;
  interval_s: number;
  needs_review: boolean;
  recordings: TracePlanRecording[];
  stop_command: string | string[] | null;
  memory: { needed_bytes: number; available_bytes: number | null } | null;
  expires_at: string | null;
};

export type CollectionState = "planned" | "collecting" | "stopping" | "done" | "failed";
export type CollectionEndedBy = "user" | "limit" | "finished" | "error" | "closed" | null;
export type RecordingItemState = "planned" | "running" | "resolving" | "done" | "failed" | "cancelled";
export type OsPartState = "waiting" | "sampling" | "done" | "failed";

export type CollectionStop = {
  requested_at: string | null;
  signal: null | "sent" | "failed" | "not_needed";
  message: string | null;
  ends_by: string | null;
};

export type SeriesDiskPoint = {
  util_pct: Num;
  read_await_ms: Num;
  write_await_ms: Num;
  read_kib_per_s: Num;
  write_kib_per_s: Num;
};

/** One sample from host_metrics.series_point(report, started_t) (SPEC 5.3). */
export type SeriesPoint = {
  at: string;
  s: number;
  cpu_busy_pct?: Num;
  cpu_iowait_pct?: Num;
  cpu_steal_pct?: Num;
  load1?: Num;
  mem_available_bytes?: Num;
  swap_pages_per_s?: Num;
  mysqld_rss_bytes?: Num;
  psi_cpu_pct?: Num;
  psi_memory_pct?: Num;
  psi_io_pct?: Num;
  disks?: Record<string, SeriesDiskPoint>;
  retrans_per_s?: Num;
  listen_overflows_per_s?: Num;
  listen_drops_per_s?: Num;
  threads?: Record<string, Num>;
};

export type CollectionOsPart = {
  state: OsPartState;
  sections: OsSection[];
  points?: SeriesPoint[];
  next?: number;
  report?: HostReport | null;
  family?: HostFamily | null;
  message?: string | null;
  late_samples?: number;
};

export type CollectionItem = {
  catalog_id: string;
  /** Null in a recording saved by 3.8.0 or 3.8.1, which kept only the result. */
  options: Record<string, number | boolean> | null;
  seconds: number | null;
  state: RecordingItemState;
  started_at: string | null;
  ended_at: string | null;
  message: string | null;
  has_result: boolean;
};

export type CollectionView = {
  collection_id: string;
  /** The server's order of its answers: a higher one describes a later state. */
  seq: number;
  /** Set here, not by the server: the answer that brought points, reports and context. */
  detail_seq?: number;
  state: CollectionState;
  ended_by: CollectionEndedBy;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  limit_s: number | null;
  interval_s: number | null;
  stop: CollectionStop;
  os: CollectionOsPart | null;
  items: CollectionItem[];
  context: RecordingContext | null;
  saved: boolean;
  audit_id: string | number | null;
  host?: string | null;
};

export type TraceRunResult = {
  collection_id: string;
  state: CollectionState;
  seq: number;
};

export type TraceResultResponse = {
  catalog_id: string;
  result: RecordingResult | null;
  message: string | null;
};

export type TraceListResponse = {
  collections: CollectionView[];
  seq: number;
  catalog: CatalogEntry[];
};

export type StackSample = { thread: string; count: number; frames: string[] };
export type StacksResult = {
  kind: "stacks";
  notes?: string[];
  total: number;
  truncated: boolean;
  early_stop_ratio: number;
  early_stop_note: string;
  stacks: StackSample[];
};
export type HistogramBucket = { low: number; high: number; count: number };
export type HistogramSeries = {
  label: string;
  count: number;
  p50: Num; p95: Num; p99: Num;
  estimated?: boolean;
  buckets: HistogramBucket[];
};
export type HistogramResult = { kind: "histogram"; notes?: string[]; unit: string; series: HistogramSeries[] };
export type TableResult = {
  kind: "table";
  notes?: string[];
  columns: { key: string; label: string; unit?: string | null }[];
  rows: Record<string, string | number | null>[];
};
/** Page faults and OOM: major faults per thread over the whole recording (no timestamp). */
export type FaultSummaryRow = { event: string; thread: string; comm: string; tid: number | null; count: number };
export type EventsResult = {
  kind: "events";
  notes?: string[];
  events: { at_s: number; fields: Record<string, string | number | null> }[];
  dropped: number;
  fault_summary?: FaultSummaryRow[];
};
export type RecordingResult = StacksResult | HistogramResult | TableResult | EventsResult | { error: string; retryable?: boolean };

export type RecordingContext = {
  started_at?: string | null;
  ended_at?: string | null;
  state?: "unavailable";
  reason?: string;
  top?: { state?: "partial" | "reset" | "unknown"; statements?: Record<string, unknown>[]; note?: string } | null;
  /** A waits-1.0 report (myflames/waits.py), or null. */
  waits?: {
    available?: boolean;
    unavailable?: string | null;
    window?: {
      status?: string;
      events?: Record<string, unknown>[];
      more?: number;
      untimed?: Record<string, unknown>[];
    } | null;
  } | null;
};

/** What Health adds when the Remote management session is not open. */
export type HostNoSession = { state: "no_session"; reason: string | null; link: unknown };
