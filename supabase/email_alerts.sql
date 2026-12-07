begin;

create table if not exists public.parking_email_subscriptions (
  user_id uuid primary key references auth.users(id) on delete cascade,
  created_at timestamptz not null default now()
);
alter table public.parking_email_subscriptions enable row level security;

revoke all on public.parking_email_subscriptions from public, anon, authenticated, service_role;
grant select, delete on public.parking_email_subscriptions to authenticated;
grant insert (user_id) on public.parking_email_subscriptions to authenticated;
grant select on public.parking_email_subscriptions, public.parking_favorites to service_role;

drop policy if exists "read own email subscription" on public.parking_email_subscriptions;
create policy "read own email subscription" on public.parking_email_subscriptions
  for select to authenticated using ((select auth.uid()) = user_id);

drop policy if exists "add own email subscription" on public.parking_email_subscriptions;
create policy "add own email subscription" on public.parking_email_subscriptions
  for insert to authenticated with check ((select auth.uid()) = user_id);

drop policy if exists "remove own email subscription" on public.parking_email_subscriptions;
create policy "remove own email subscription" on public.parking_email_subscriptions
  for delete to authenticated using ((select auth.uid()) = user_id);

commit;
