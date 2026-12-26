-- One product, many people. Every person-owned row carries or reaches person_id.
-- Business times (due_at, next_at, ...) are always passed in from app/clock.py; now() defaults are audit only.
create table people (
  id bigint generated always as identity primary key,
  name text not null,
  called text check (length(called) <= 40),  -- what they like to be called, as their family says it
  phone text not null unique check (phone ~ '^\+91\d{10}$'),
  language text not null check (language in ('Hindi','Tamil','Telugu','Bengali','Marathi','Gujarati','Kannada','Malayalam','Punjabi','Odia','Assamese','English')),
  timezone text not null default 'Asia/Kolkata',
  address text,
  area text,  -- town or locality; the only place detail a search may use
  family_name text, family_relation text,
  family_phone text check (family_phone ~ '^\+91\d{10}$'),
  family_language text not null default 'English',
  family_login text, family_password_hash text,  -- one login may look after several people
  paused_until timestamptz,  -- 'infinity' until resumed
  created_at timestamptz not null default now()
);
create table providers (  -- shops and workers who signed up; their phone is also their login
  id bigint generated always as identity primary key,
  name text not null check (length(name) <= 100),
  kind text not null,  -- one of KINDS in app/providers.py
  phone text not null unique check (phone ~ '^\+91\d{10}$'),
  areas text not null check (length(areas) <= 300),  -- towns or localities, with commas
  hours text not null default '' check (length(hours) <= 100),
  is_open boolean not null default true,  -- takes requests now
  password_hash text not null,
  created_at timestamptz not null default now()
);
create table contacts (
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  name text not null check (length(name) <= 100),
  kind text not null default 'other',
  phone text not null check (phone ~ '^\+91\d{10}$'),
  source text not null check (source in ('setup','person','family','found','provider')),
  provider_id bigint references providers,
  used_at timestamptz,  -- first finished call to it that was not fraud; null = new number
  created_at timestamptz not null default now(),
  unique (person_id, phone),
  unique (id, person_id)
);
create table blocked_numbers (
  phone text not null, direction text not null check (direction in ('in','out')),
  reason text not null, created_at timestamptz not null default now(),
  primary key (phone, direction)
);
create table memory (
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  kind text not null check (kind in ('fact','supply','preference')),
  key text not null check (length(key) <= 80),
  value text not null check (length(value) <= 300),
  data jsonb not null default '{}',
  contact_id bigint,
  due_on date,
  expires_on date,
  source text not null check (source in ('setup','family','conversation')),
  source_conversation_id bigint,
  noted_at timestamptz not null default now(),
  active boolean not null default true,
  check (source <> 'conversation' or source_conversation_id is not null),
  unique (id, person_id),
  foreign key (contact_id, person_id) references contacts (id, person_id)
);
create unique index memory_one_active on memory (person_id, lower(key)) where active;
create table reminders (
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  text text not null check (length(text) <= 300),
  repeat text not null default 'none' check (repeat in ('none','daily','weekly','monthly')),
  next_at timestamptz,
  pending_since timestamptz,  -- fired and not yet heard
  tries int not null default 0 check (tries between 0 and 3),  -- for this firing only
  ends_on date,
  task jsonb,  -- null: just remind. Otherwise an ErrandDraft the agent may start when due
  active boolean not null default true,
  created_by text not null check (created_by in ('person','agent','family')),
  created_at timestamptz not null default now(),
  check (not active or next_at is not null or pending_since is not null),
  unique (id, person_id)
);
create table errands (
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  kind text not null,  -- name of a file in errand_types/
  goal text not null check (length(goal) <= 300),
  details jsonb not null default '{}',
  contact_id bigint, memory_id bigint, reminder_id bigint,
  memory_due_on date,                -- which due date of that memory it answers
  item_id bigint unique,             -- the item that asked for it
  after_errand_id bigint,            -- it waited for this one
  replaces_errand_id bigint unique,  -- cancel-and-restart after a change
  schedules_used int not null default 0 check (schedules_used between 0 and 3),
  searched_at timestamptz,
  has_personal boolean not null default false,
  started_by text not null check (started_by in ('person','agent','family')),
  yes_first boolean not null default false,
  confirmed_at timestamptz, confirmed_evidence jsonb,
  status text not null default 'open' check (status in ('open','closed')),
  outcome text check (outcome in ('done','answered','declined','not_approved','unreachable','refused','unclear','unknown','fraud','stopped_unsure','cancelled','needs_family','not_allowed')),
  answer text,
  created_at timestamptz not null default now(), closed_at timestamptz,
  check (status = 'open' or (outcome is not null and closed_at is not null)),
  unique (id, person_id),
  foreign key (contact_id, person_id) references contacts (id, person_id),
  foreign key (memory_id, person_id) references memory (id, person_id),
  check (after_errand_id < id), check (replaces_errand_id < id),
  check (started_by <> 'agent' or memory_id is null or memory_due_on is not null),
  foreign key (reminder_id, person_id) references reminders (id, person_id),
  foreign key (after_errand_id, person_id) references errands (id, person_id),
  foreign key (replaces_errand_id, person_id) references errands (id, person_id)
);
create unique index errands_one_per_due_date on errands (memory_id, memory_due_on) where started_by = 'agent' and memory_id is not null and replaces_errand_id is null;
create unique index errands_one_open_per_contact on errands (person_id, contact_id) where status = 'open' and contact_id is not null;
create table conversations (  -- one phone call today; one chat session on a later channel
  id bigint generated always as identity primary key,
  ref uuid not null unique default gen_random_uuid(),
  channel text not null default 'phone' check (channel in ('phone')),
  person_id bigint references people,  -- null: unknown caller
  errand_id bigint, contact_id bigint, offer_id bigint, commitment_id bigint,
  item_id bigint, event_id bigint,  -- tell_family: her message, or a red alert
  purpose text not null check (purpose in ('inbound','ask_service','commit','ask_elder','tell_elder','tell_family')),
  other_number text not null,
  try int not null default 1,
  state text not null check (state in ('queued','starting','active','ended','lost','cancelled')),
  result text check (result in ('connected','no_answer','busy','failed')),
  variables jsonb not null default '{}',
  token_hash text unique, provider_id text unique, interaction_id text unique,
  reading jsonb, read_at timestamptz,
  unprompted boolean not null default false,
  reaction text check (reaction in ('yes','no','ignored')),  -- to an unprompted contact
  heard boolean,  -- the message was listened to
  cancel_reason text,
  lookups int not null default 0 check (lookups between 0 and 3),
  claimed_until timestamptz,
  duration_s numeric, cost_paise int not null default 0,
  created_at timestamptz not null default now(), started_at timestamptz, ended_at timestamptz,
  check ((purpose = 'commit') = (commitment_id is not null)),
  check (purpose not in ('ask_service','commit') or (contact_id is not null and errand_id is not null)),
  check (purpose <> 'ask_elder' or errand_id is not null),
  check (offer_id is null or purpose = 'ask_elder'),
  check (num_nonnulls(item_id, event_id) = (case when purpose = 'tell_family' then 1 else 0 end)),
  check (purpose = 'inbound' or person_id is not null),
  check (state <> 'ended' or result is not null),
  unique (id, offer_id),
  unique (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (contact_id, person_id) references contacts (id, person_id)
);
create unique index conversations_try on conversations (errand_id, purpose, try) where errand_id is not null and purpose <> 'inbound';
create unique index conversations_alert_try on conversations (event_id, try) where event_id is not null;
create unique index conversations_message_try on conversations (item_id, try) where item_id is not null;
create unique index conversations_one_active_out on conversations (other_number) where purpose <> 'inbound' and state in ('queued','starting','active');
alter table memory add foreign key (source_conversation_id, person_id) references conversations (id, person_id);
create table requests (  -- one normalised thing somebody said or typed, whatever the channel
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  channel text not null check (channel in ('phone','web')),
  from_role text not null check (from_role in ('person','family')),
  trust text not null check (trust in ('verified','unverified','family')),
  text text not null check (length(text) <= 2000),
  conversation_id bigint unique,
  understood_at timestamptz,
  created_at timestamptz not null default now(),
  check ((channel = 'phone') = (conversation_id is not null)),
  check ((channel = 'web') = (trust = 'family')),
  unique (id, person_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id)
);
create table items (  -- a request split into separate things to handle
  id bigint generated always as identity primary key,
  request_id bigint not null, person_id bigint not null,
  type text not null check (type in ('errand','reminder','remember','forget','change','question','tell_family','unsupported')),
  data jsonb not null,
  status text not null default 'open' check (status in ('open','handled','dropped')),
  after_item_id bigint,    -- an earlier item of the same request that has no errand yet
  after_errand_id bigint,  -- do not start until this errand closes
  check (after_item_id < id),
  unique (id, person_id), unique (id, request_id),
  foreign key (after_item_id, request_id) references items (id, request_id),
  foreign key (after_errand_id, person_id) references errands (id, person_id),
  foreign key (request_id, person_id) references requests (id, person_id)
);
alter table conversations add foreign key (item_id, person_id) references items (id, person_id);
alter table errands add foreign key (item_id, person_id) references items (id, person_id);
create table topics (  -- what one call to her also covers: results, answers and reminders together
  id bigint generated always as identity primary key,
  conversation_id bigint not null, person_id bigint not null,
  errand_id bigint, reminder_id bigint, item_id bigint,
  told boolean not null default false,
  check (num_nonnulls(errand_id, reminder_id, item_id) = 1),
  unique (conversation_id, errand_id), unique (conversation_id, reminder_id), unique (conversation_id, item_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (reminder_id, person_id) references reminders (id, person_id),
  foreign key (item_id, person_id) references items (id, person_id)
);
create table offers (  -- never edited; a new price is a new row
  id bigint generated always as identity primary key,
  person_id bigint not null, errand_id bigint not null, contact_id bigint not null,
  conversation_id bigint,  -- null: her own message to pass on
  kind text not null check (kind in ('order','booking','cancellation','message')),
  what text not null check (length(what) <= 300),
  amount_paise bigint check (amount_paise >= 0),    -- null: no price was given
  when_text text,
  is_limit boolean not null default false,  -- her own terms: amount_paise is the most it may cost, conversation_id the call where she said so
  created_at timestamptz not null default now(),
  check (not is_limit or conversation_id is not null),
  check (kind <> 'order' or amount_paise is not null),  -- an order always has a price
  unique (id, errand_id, contact_id), unique (id, errand_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (contact_id, person_id) references contacts (id, person_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id)
);
alter table conversations add foreign key (offer_id, errand_id) references offers (id, errand_id);
create table consents (  -- only a real yes: to an offer we asked her about, or to her own limit in the call where she set it
  id bigint generated always as identity primary key,
  offer_id bigint not null unique, errand_id bigint not null, contact_id bigint not null, conversation_id bigint not null,
  shared_fields text[] not null default '{}',
  evidence jsonb not null, scores jsonb not null,
  created_at timestamptz not null,  -- when she said yes, from app/clock.py: a yes grows old
  unique (id, offer_id, errand_id, contact_id),
  foreign key (offer_id, errand_id, contact_id) references offers (id, errand_id, contact_id),
  foreign key (conversation_id) references conversations
);
create function consent_needs_an_answered_call() returns trigger language plpgsql as $$ begin
  if not exists (select 1 from conversations c join offers o on o.id = new.offer_id
      where c.id = new.conversation_id and c.state = 'ended' and c.result = 'connected'
        and (c.offer_id = o.id or (o.is_limit and o.conversation_id = c.id and c.purpose in ('inbound','ask_elder','tell_elder')))) then
    raise exception 'consent needs a call with her about this offer that was answered and has ended';
  end if;
  return new;
end $$;
create trigger consents_answered before insert on consents for each row execute function consent_needs_an_answered_call();
create table commitments (
  id bigint generated always as identity primary key,
  consent_id bigint not null unique, offer_id bigint not null, errand_id bigint not null, contact_id bigint not null,
  status text not null default 'placing' check (status in ('placing','confirmed','refused','superseded','not_placed','unknown')),
  amount_paise bigint check (amount_paise >= 0), when_text text,  -- what they really confirmed
  evidence jsonb,
  created_at timestamptz not null default now(), updated_at timestamptz not null default now(),
  unique (id, errand_id, contact_id),
  foreign key (consent_id, offer_id, errand_id, contact_id) references consents (id, offer_id, errand_id, contact_id)
);
create unique index commitments_one_live on commitments (errand_id) where status in ('placing','confirmed','unknown');
alter table conversations add foreign key (commitment_id, errand_id, contact_id) references commitments (id, errand_id, contact_id);
create table wakeups (
  id bigint generated always as identity primary key,
  person_id bigint not null references people,
  errand_id bigint, conversation_id bigint, request_id bigint, reminder_id bigint,
  reason text not null check (reason in ('request','conversation_ended','scheduled','reminder_due','daily_review','deferred')),
  note text, dedupe_key text not null unique,
  due_at timestamptz not null,
  status text not null default 'pending' check (status in ('pending','running','done','failed','cancelled')),
  attempts int not null default 0, claimed_until timestamptz,
  created_at timestamptz not null default now(),
  unique (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id),
  foreign key (request_id, person_id) references requests (id, person_id),
  foreign key (reminder_id, person_id) references reminders (id, person_id)
);
create unique index wakeups_one_running on wakeups (person_id) where status = 'running';
create unique index wakeups_no_duplicate on wakeups (errand_id) where status = 'pending' and reason = 'scheduled';
create unique index wakeups_one_deferred on wakeups (person_id) where status = 'pending' and reason = 'deferred';
create index wakeups_due on wakeups (due_at) where status = 'pending';
create table inbox (  -- raw deliveries; payload is set to null once processed
  id bigint generated always as identity primary key,
  source text not null check (source in ('webhook','poll','lookup','alert')),
  conversation_id bigint references conversations,
  dedupe_key text not null unique, payload jsonb,
  received_at timestamptz not null default now(), claimed_until timestamptz, processed_at timestamptz,
  attempts int not null default 0, error text
);
create table usage (
  id bigint generated always as identity primary key,
  person_id bigint references people, errand_id bigint, conversation_id bigint references conversations,
  what text not null check (what in ('understand','read','judge','decide','answer','translate')),
  model text not null, tokens_in int not null default 0, tokens_out int not null default 0,
  latency_ms int not null, cost_paise numeric not null default 0,
  created_at timestamptz not null default now(),
  check (errand_id is null or person_id is not null),
  unique (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id)
);
create table decisions (
  id bigint generated always as identity primary key,
  wakeup_id bigint not null, person_id bigint not null, errand_id bigint,
  step int not null, input_summary jsonb not null, offered jsonb not null,
  tool text not null, arguments jsonb not null,
  allowed boolean not null, gate_reason text,
  usage_id bigint,
  created_at timestamptz not null default now(),
  unique (wakeup_id, step),
  foreign key (wakeup_id, person_id) references wakeups (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (usage_id, person_id) references usage (id, person_id)
);
create table events (  -- append-only history; amber and red are alerts on the family page
  id bigint generated always as identity primary key,
  person_id bigint references people, errand_id bigint, conversation_id bigint references conversations,
  kind text not null, level text not null default 'info' check (level in ('info','amber','red')),
  text text not null, evidence jsonb,
  created_at timestamptz not null default now(),
  check (errand_id is null or person_id is not null),
  unique (id, person_id),
  foreign key (errand_id, person_id) references errands (id, person_id),
  foreign key (conversation_id, person_id) references conversations (id, person_id)
);
alter table conversations add foreign key (event_id, person_id) references events (id, person_id);
create function no_change() returns trigger language plpgsql as $$ begin raise exception '% rows cannot be changed', tg_table_name; end $$;
create trigger offers_fixed before update or delete on offers for each row execute function no_change();
create trigger consents_fixed before update or delete on consents for each row execute function no_change();
create trigger events_fixed before update or delete on events for each row execute function no_change();
create table switches (name text primary key, is_on boolean not null default false);
insert into switches (name) values ('pause_everything');
