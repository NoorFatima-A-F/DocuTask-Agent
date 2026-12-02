import { useQuery } from '@tanstack/react-query';
import { api } from '../api/api';

/** Shown on every page (signed in or not) when the server runs with DEMO_MODE. */
export function DemoBanner() {
  const config = useQuery({ queryKey: ['config'], queryFn: api.config, staleTime: Infinity });
  const c = config.data;
  if (!c?.demo_mode) return null;
  return (
    <div role="note" aria-label="Demo notice" className="border-b border-amber-700 bg-amber-950 px-4 py-2 text-sm text-amber-100">
      <p className="mx-auto max-w-6xl">
        <strong>Public demo.</strong> Do not upload personal or sensitive documents. Uploads and results are
        deleted after {c.demo_retention_hours} hours. Limits: {c.demo_daily_extractions_per_user} extractions per user
        per day, {c.demo_daily_extractions_total} in total per day, files up to {c.max_upload_mb} MB.
      </p>
    </div>
  );
}
