// Shared job types and how jobs are labeled and colored in the UI.

export type Tone = "good" | "bad" | "neutral" | "busy";

export function jobTone(status: string): Tone {
  if (status === "succeeded") return "good";
  if (status === "failed") return "bad";
  if (status === "running" || status === "pending") return "busy";
  return "neutral";
}

export interface Job {
  id: string;
  device_id: string;
  action: string;
  status: string;
  params: { target_version?: string };
  attempts: number;
  max_attempts: number;
  run_after: string | null;
  error: string | null;
  created_at: string;
  updated_at: string;
}

export function jobLabel(job: Job): string {
  if (job.status === "pending" && job.run_after) {
    return `retrying · ${job.attempts}/${job.max_attempts}`;
  }
  if (job.attempts > 1 && (job.status === "pending" || job.status === "running")) {
    return `${job.status} · ${job.attempts}/${job.max_attempts}`;
  }
  return job.status;
}
