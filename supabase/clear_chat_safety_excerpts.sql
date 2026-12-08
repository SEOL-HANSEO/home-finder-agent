-- Remove previously stored free-text excerpts from blocked chatbot safety reports.
-- Run in Supabase SQL Editor after deploying the privacy-minimized security_agent.py.
update public.parking_security_reports
set content_excerpt = ''
where content_excerpt <> '';
