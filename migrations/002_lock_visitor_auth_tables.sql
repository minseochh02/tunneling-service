-- C-1: visitor Google/Supabase tokens must not be readable via the public anon key.
-- The tunnel gateway reaches these tables with the service_role key, which bypasses RLS.
-- Run once in the EGDesk Supabase project after 001_visitor_auth_tables.sql.

ALTER TABLE public.visitor_auth_pending ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.visitor_auth_codes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.visitor_auth_sessions ENABLE ROW LEVEL SECURITY;

REVOKE ALL ON TABLE public.visitor_auth_pending FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.visitor_auth_codes FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.visitor_auth_sessions FROM PUBLIC, anon, authenticated;

GRANT ALL ON TABLE public.visitor_auth_pending TO service_role;
GRANT ALL ON TABLE public.visitor_auth_codes TO service_role;
GRANT ALL ON TABLE public.visitor_auth_sessions TO service_role;
