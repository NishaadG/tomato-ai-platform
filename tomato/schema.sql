-- One Postgres holds everything: settings, counters, the trace queue and the trace store.
create extension if not exists vector;

create table if not exists teams (
  id text primary key, name text not null, policy text not null default 'cheapest',
  rpm int not null default 60, budget_tokens bigint, budget_inr numeric,
  blocked_topics text[] not null default '{}',
  cache_on boolean not null default true, cache_threshold real not null default 0.84, cache_ttl_s int not null default 3600,
  is_eval boolean not null default false, created_at timestamptz not null default now());

create table if not exists api_keys (
  hash text primary key, team_id text not null references teams on delete cascade, name text not null, prefix text not null,
  rpm int, hits int[] not null default array_fill(0, array[60]), last_sec bigint not null default 0, created_at timestamptz not null default now(), revoked_at timestamptz);

-- What a team has used this month, and money put aside for calls that are still running.
create table if not exists usage (
  team_id text references teams on delete cascade, month date, requests int not null default 0,
  tokens_in bigint not null default 0, tokens_out bigint not null default 0, inr numeric not null default 0, primary key (team_id, month));
create table if not exists holds (
  id text primary key, team_id text not null references teams on delete cascade, tokens int not null, inr numeric not null, expires_at timestamptz not null);
create index if not exists holds_team on holds (team_id, expires_at);

create table if not exists routes (
  team_id text references teams on delete cascade, name text, policy text not null default 'cheapest',
  models text[] not null default '{}', experiment jsonb, shadow jsonb, primary key (team_id, name));

-- Health of each model, shared by every running copy of the gateway.
create table if not exists health (
  model text primary key, enabled boolean not null default true, fails int not null default 0, trips int not null default 0,
  open_until timestamptz, probe_until timestamptz, last_error text, ewma_ms real,
  day date not null default current_date, used int not null default 0, updated_at timestamptz not null default now());

create table if not exists cache_entries (
  id bigserial primary key, team_id text not null references teams on delete cascade, scope text not null, question_hash text not null,
  question text not null, embedding halfvec(768), answer jsonb not null, trace_id text not null, hits int not null default 0,
  created_at timestamptz not null default now(), expires_at timestamptz not null, unique (team_id, scope, question_hash));

create table if not exists trace_queue (id bigserial primary key, body jsonb not null);
create table if not exists traces (
  id text primary key, at timestamptz not null, team_id text not null, kind text not null, session text, route text, policy text,
  status int not null, error text, provider text, model text, tokens_in int not null default 0, tokens_out int not null default 0,
  inr numeric not null default 0, ms int not null, first_ms int, overhead_ms real, cache text, fallback boolean not null default false,
  stream boolean not null default false, attempts jsonb, redacted jsonb, prompt text, variant text, request jsonb, response jsonb, score int);
create index if not exists traces_at on traces (at desc);
create index if not exists traces_team on traces (team_id, at desc);
create index if not exists traces_session on traces (session) where session is not null;

create table if not exists prompts (name text primary key, live_version int not null default 1, about text not null default '');
create table if not exists prompt_versions (
  name text references prompts on delete cascade, version int, template text not null, note text not null default '',
  created_at timestamptz not null default now(), primary key (name, version));

create table if not exists eval_sets (name text primary key, prompt text not null references prompts on delete cascade, about text not null default '');
create table if not exists eval_cases (
  id serial primary key, set_name text not null references eval_sets on delete cascade, variables jsonb not null, checks jsonb not null);
create table if not exists eval_runs (
  id text primary key, set_name text not null references eval_sets on delete cascade, versions int[] not null, models text[] not null,
  status text not null default 'queued', error text, created_at timestamptz not null default now(), beat_at timestamptz, finished_at timestamptz);
create table if not exists eval_results (
  run_id text references eval_runs on delete cascade, case_id int references eval_cases on delete cascade, version int, model text,
  passed boolean, output text, why text, ms int, inr numeric, tokens int, primary key (run_id, case_id, version, model));

create table if not exists shadow_runs (
  trace_id text primary key, at timestamptz not null default now(), team_id text not null, route text not null,
  main_model text, shadow_model text, question text, main_answer text, shadow_answer text,
  main_ms int, shadow_ms int, main_inr numeric, shadow_inr numeric, likeness real, error text);

create table if not exists orders (
  id text primary key, customer text not null, restaurant text not null, items jsonb not null, total_inr int not null, status text not null,
  placed_at timestamptz not null, delivered_at timestamptz, notes text not null default '');
create table if not exists refunds (
  order_id text primary key references orders on delete cascade, amount_inr int not null, reason text not null, state text not null,
  session text, at timestamptz not null default now());

-- The one database call on the hot path before a model is called. It finds the key and its team, counts the request,
-- checks the limits and puts the expected cost aside, all in one step, so 50 calls at once cannot slip past a budget.
create or replace function admit(p_hash text, p_hold text, p_tokens int, p_inr numeric) returns jsonb language plpgsql as $$
declare k api_keys; t teams; u usage; lim int; made int; s bigint := floor(extract(epoch from clock_timestamp())); h_tokens bigint; h_inr numeric; this_month date := date_trunc('month', now());
begin
  perform set_config('synchronous_commit', 'off', true);  -- a crash may lose the last few counts, waiting for the disk costs more
  select * into k from api_keys where hash = p_hash and revoked_at is null for update;
  if not found then return '{"refuse":"key"}'; end if;
  select * into t from teams where id = k.team_id;
  lim := least(coalesce(k.rpm, t.rpm), t.rpm);
  -- Requests per minute: one counter for each of the last 60 seconds. The same small amount of work for any limit.
  if s - k.last_sec >= 60 then k.hits := array_fill(0, array[60]);
  else for i in 1 .. s - k.last_sec loop k.hits[(k.last_sec + i) % 60 + 1] := 0; end loop; end if;
  select sum(x) into made from unnest(k.hits) x;
  if made >= lim then
    for i in 1 .. 60 loop  -- from the oldest second on: when have enough requests left the window?
      made := made - k.hits[(s + i) % 60 + 1];
      if made < lim then
        return jsonb_build_object('refuse', 'rpm', 'limit', lim, 'team', to_jsonb(t), 'wait', i); end if;
    end loop;
    return jsonb_build_object('refuse', 'rpm', 'limit', lim, 'team', to_jsonb(t), 'wait', 60);
  end if;
  insert into usage (team_id, month) values (t.id, this_month) on conflict do nothing;
  select * into u from usage where team_id = t.id and month = this_month for update;
  select coalesce(sum(tokens), 0), coalesce(sum(inr), 0) into h_tokens, h_inr from holds where team_id = t.id and expires_at > now();
  if t.budget_tokens is not null and u.tokens_in + u.tokens_out + h_tokens >= t.budget_tokens then
    return jsonb_build_object('refuse', 'tokens', 'limit', t.budget_tokens, 'used', u.tokens_in + u.tokens_out, 'team', to_jsonb(t)); end if;
  if t.budget_inr is not null and u.inr + h_inr >= t.budget_inr then
    return jsonb_build_object('refuse', 'inr', 'limit', t.budget_inr, 'used', u.inr, 'team', to_jsonb(t)); end if;
  k.hits[s % 60 + 1] := k.hits[s % 60 + 1] + 1;
  update api_keys set hits = k.hits, last_sec = s where hash = p_hash;
  insert into holds values (p_hold, t.id, p_tokens, p_inr, now() + interval '6 minutes') on conflict do nothing;
  return jsonb_build_object('team', to_jsonb(t), 'key', k.prefix, 'left', lim - made - 1, 'limit', lim,
    'routes', (select jsonb_object_agg(r.name, to_jsonb(r)) from routes r where r.team_id = t.id));
end $$;

-- After the answer: swap the money put aside for the real cost. Only the call that removes the hold may charge, so a repeat costs nothing.
create or replace function settle(p_hold text, p_team text, p_in int, p_out int, p_inr numeric) returns void language sql as $$
  with gone as (delete from holds where id = p_hold returning 1)
  insert into usage as u (team_id, month, requests, tokens_in, tokens_out, inr) select p_team, date_trunc('month', now()), 1, p_in, p_out, p_inr from gone
  on conflict (team_id, month) do update set requests = u.requests + 1, tokens_in = u.tokens_in + p_in, tokens_out = u.tokens_out + p_out, inr = u.inr + p_inr;
$$;

-- The worker's step from queue to store. Skipping locked rows lets several workers run without doing anything twice.
create or replace function drain(p_max int default 500) returns int language sql as $$
  with taken as (delete from trace_queue where id in (select id from trace_queue order by id for update skip locked limit p_max) returning body),
  stored as (insert into traces select t.* from taken, jsonb_populate_record(null::traces, taken.body) t on conflict (id) do nothing returning 1)
  select count(*)::int from stored;
$$;

-- The one database call after the answer: settle the money and put the trace in the queue, together or not at all.
create or replace function finish(p_hold text, p_team text, p_in int, p_out int, p_inr numeric, p_trace jsonb) returns void language sql as $$
  select settle(p_hold, p_team, p_in, p_out, p_inr);
  insert into trace_queue (body) values (p_trace);
$$;

create table if not exists sessions (hash text primary key, role text not null, expires_at timestamptz not null);
create table if not exists audit (id bigserial primary key, at timestamptz not null default now(), who text not null, what text not null);
