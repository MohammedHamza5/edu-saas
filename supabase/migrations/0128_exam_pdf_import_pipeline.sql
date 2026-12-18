-- ============================================================================
-- 0128_exam_pdf_import_pipeline.sql
-- Adds live progress tracking and indexed tenant lookups on public.qb_jobs
-- so teachers can upload full exam PDFs, track per-question progress, and
-- always receive a student-hidden DRAFT exam ready for 3-tier verification.
-- ============================================================================

ALTER TABLE public.qb_jobs
  ADD COLUMN IF NOT EXISTS progress jsonb NOT NULL DEFAULT '{}'::jsonb,
  ADD COLUMN IF NOT EXISTS requested_by uuid REFERENCES public.users(id);

-- Composite index for fast per-tenant job history & polling (zero Sequential Scan)
CREATE INDEX IF NOT EXISTS idx_qb_jobs_tenant_kind_created
  ON public.qb_jobs (tenant_id, kind, created_at DESC);

-- Ensure least-privilege grants on qb_jobs (teachers may read/queue; only service_role mutates)
REVOKE UPDATE, DELETE ON TABLE public.qb_jobs FROM anon, authenticated;
GRANT SELECT, INSERT ON TABLE public.qb_jobs TO authenticated;

-- Refresh RLS policies to wrap auth check cleanly per Supabase Postgres Best Practices
DROP POLICY IF EXISTS "qb_jobs_teacher_select" ON public.qb_jobs;
CREATE POLICY "qb_jobs_teacher_select" ON public.qb_jobs
  FOR SELECT TO authenticated
  USING ((SELECT public.qb_is_teacher(tenant_id)));

DROP POLICY IF EXISTS "qb_jobs_teacher_insert" ON public.qb_jobs;
CREATE POLICY "qb_jobs_teacher_insert" ON public.qb_jobs
  FOR INSERT TO authenticated
  WITH CHECK ((SELECT public.qb_is_teacher(tenant_id)));

NOTIFY pgrst, 'reload schema';
