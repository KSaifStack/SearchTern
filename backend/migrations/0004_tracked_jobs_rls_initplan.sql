-- 0004: stop re-evaluating auth.uid() for every row in tracked_jobs policies.
--
-- Supabase's advisor flags "Auth RLS Initialization Plan" on policies whose
-- expression calls auth.uid() directly. The planner treats the call as volatile,
-- so it runs once per candidate row instead of once per statement. Wrapping it
-- as (SELECT auth.uid()) makes the result an InitPlan: evaluated once, then
-- reused, which is what the existing SELECT and UPDATE policies already do.
--
-- Definitions, names and roles are unchanged; only the expression is wrapped.
-- Forward only, idempotent, and safe to run twice.

BEGIN;

DROP POLICY IF EXISTS "Users can view their own tracked jobs" ON public.tracked_jobs;
CREATE POLICY "Users can view their own tracked jobs"
    ON public.tracked_jobs
    FOR SELECT
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

DROP POLICY IF EXISTS "Users can insert their own tracked jobs" ON public.tracked_jobs;
CREATE POLICY "Users can insert their own tracked jobs"
    ON public.tracked_jobs
    FOR INSERT
    TO authenticated
    WITH CHECK ((SELECT auth.uid()) = user_id);

DROP POLICY IF EXISTS "Users can update their own tracked jobs" ON public.tracked_jobs;
CREATE POLICY "Users can update their own tracked jobs"
    ON public.tracked_jobs
    FOR UPDATE
    TO authenticated
    USING ((SELECT auth.uid()) = user_id)
    WITH CHECK ((SELECT auth.uid()) = user_id);

-- The DELETE policy was created for PUBLIC, which includes the anonymous role.
-- auth.uid() is NULL there so no row ever matched, but the policy is pointless
-- for anon and the advisor reports it the same way. Restrict it to authenticated
-- users and keep the same predicate.
DROP POLICY IF EXISTS "Users can delete their own tracked jobs" ON public.tracked_jobs;
CREATE POLICY "Users can delete their own tracked jobs"
    ON public.tracked_jobs
    FOR DELETE
    TO authenticated
    USING ((SELECT auth.uid()) = user_id);

COMMIT;

-- Verify afterwards: no policy on tracked_jobs may call auth.uid() bare.
--   SELECT policyname, cmd, qual FROM pg_policies
--   WHERE schemaname = 'public' AND tablename = 'tracked_jobs';
