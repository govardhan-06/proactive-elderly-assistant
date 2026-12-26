-- Run on an empty database after schema.sql. Everything before CHECK 01 is setup and must succeed.
-- Each "-- CHECK nn refused|accepted: name" labels the single statement below it.
insert into people(name,phone,language) values('A','+919000000001','Malayalam'),('B','+919000000009','Hindi');
insert into contacts(person_id,name,phone,source) values(1,'P','+919000000002','setup'),(1,'Q','+919000000003','person'),(2,'P','+919000000002','setup');
insert into errands(person_id,kind,goal,contact_id,started_by) values(1,'refill','g',1,'person');
insert into offers(person_id,errand_id,contact_id,kind,what,amount_paise) values(1,1,1,'order','x',48000),(1,1,1,'booking','y',null);
insert into conversations(person_id,errand_id,offer_id,purpose,other_number,state,result) values(1,1,1,'ask_elder','+919000000001','ended','connected');
insert into conversations(person_id,errand_id,purpose,other_number,state,result) values(1,1,'inbound','+919000000001','ended','connected');
insert into requests(person_id,channel,from_role,trust,text,conversation_id) values(1,'phone','person','unverified','t',2);
insert into requests(person_id,channel,from_role,trust,text) values(2,'web','family','family','t');
insert into items(request_id,person_id,type,data) values(1,1,'errand','{}'),(1,1,'errand','{}'),(2,2,'errand','{}');
insert into events(person_id,kind,level,text) values(1,'emergency','red','t'),(2,'emergency','red','t');
insert into memory(person_id,kind,key,value,source,due_on) values(1,'supply','m','v','setup','2027-01-10');
insert into reminders(person_id,text,next_at,created_by) values(1,'r',now(),'person'),(2,'r',now(),'person');
insert into errands(person_id,kind,goal,contact_id,started_by) values(2,'refill','g',3,'person');
insert into conversations(person_id,errand_id,offer_id,purpose,other_number,state,result,try) values(1,1,2,'ask_elder','+919000000001','ended','no_answer',2),(1,1,2,'ask_elder','+919000000001','lost',null,3);
insert into conversations(person_id,purpose,other_number,state,result) values(2,'inbound','+919000000009','ended','connected');
insert into conversations(person_id,errand_id,offer_id,purpose,other_number,state,result,try) values(1,1,2,'ask_elder','+919000000001','ended','connected',4);

-- CHECK 01 refused: consent from an inbound call
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores,created_at) values(1,1,1,2,'{}','{}',now());
-- CHECK 02 refused: consent for an offer that call was not about
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores,created_at) values(2,1,1,1,'{}','{}',now());
-- CHECK 03 refused: commit call without a commitment
insert into conversations(person_id,errand_id,contact_id,purpose,other_number,state) values(1,1,1,'commit','+919000000002','queued');
-- CHECK 04 accepted: consent from her call about that offer
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores,created_at) values(1,1,1,1,'{}','{}',now());
-- CHECK 05 refused: commitment for a different offer than the consent
insert into commitments(consent_id,offer_id,errand_id,contact_id) select id,2,1,1 from consents;
-- CHECK 06 accepted: commitment for the consented offer
insert into commitments(consent_id,offer_id,errand_id,contact_id) select id,offer_id,errand_id,contact_id from consents;
-- CHECK 07 refused: commit call to another contact
insert into conversations(person_id,errand_id,contact_id,commitment_id,purpose,other_number,state) select 1,1,2,id,'commit','+919000000003','queued' from commitments;
-- CHECK 08 accepted: commit call to the agreed contact
insert into conversations(person_id,errand_id,contact_id,commitment_id,purpose,other_number,state) select 1,1,1,id,'commit','+919000000002','queued' from commitments;
-- CHECK 09 refused: second active call to one number
insert into conversations(person_id,errand_id,contact_id,purpose,other_number,state) values(1,1,1,'ask_service','+919000000002','queued');
-- CHECK 10 refused: editing an offer
update offers set amount_paise=1;
-- CHECK 11 refused: second open errand with one contact
insert into errands(person_id,kind,goal,contact_id,started_by) values(1,'refill','g',1,'person');
-- CHECK 12 refused: errand with another person's contact
insert into errands(person_id,kind,goal,contact_id,started_by) values(1,'refill','g',3,'person');
-- CHECK 13 refused: an order with no price
insert into offers(person_id,errand_id,contact_id,kind,what) values(1,1,1,'order','x');
-- CHECK 14 accepted: two open errands of one kind with no contact yet
insert into errands(person_id,kind,goal,started_by,item_id) values(1,'general','g','person',1),(1,'general','h','person',2);
-- CHECK 15 refused: a second errand for one item
insert into errands(person_id,kind,goal,started_by,item_id) values(1,'general','g','person',1);
-- CHECK 16 refused: an errand from another person's item
insert into errands(person_id,kind,goal,started_by,item_id) values(1,'general','g','person',3);
-- CHECK 17 refused: waiting for another person's errand
insert into items(request_id,person_id,type,data,after_errand_id) values(2,2,'errand','{}',1);
-- CHECK 18 accepted: waiting for her own errand
insert into items(request_id,person_id,type,data,after_errand_id) values(1,1,'errand','{}',1);
-- CHECK 19 refused: waiting for an item of another request
insert into items(request_id,person_id,type,data,after_item_id) values(2,2,'errand','{}',1);
-- CHECK 20 accepted: waiting for an earlier item of the same request
insert into items(request_id,person_id,type,data,after_item_id) values(1,1,'errand','{}',2);
-- CHECK 21 refused: a fourth schedule for one errand
update errands set schedules_used=4 where id=1;
-- CHECK 22 accepted: agent starts one errand for a due date
insert into errands(person_id,kind,goal,started_by,memory_id,memory_due_on) values(1,'refill','g','agent',1,'2027-01-10');
-- CHECK 23 refused: agent raises the same due date again
insert into errands(person_id,kind,goal,started_by,memory_id,memory_due_on) values(1,'refill','g','agent',1,'2027-01-10');
-- CHECK 24 refused: agent errand from memory without its due date
insert into errands(person_id,kind,goal,started_by,memory_id) values(1,'refill','g','agent',1);
-- CHECK 25 refused: active reminder with neither a next time nor a pending firing
update reminders set next_at=null where id=1;
-- CHECK 26 accepted: a fired one-time reminder stays owned until heard
update reminders set next_at=null, pending_since=now() where id=1;
-- CHECK 27 refused: a fourth try of one firing
update reminders set tries=4 where id=1;
-- CHECK 28 refused: family call with no message or alert
insert into conversations(person_id,purpose,other_number,state) values(1,'tell_family','+919000000005','queued');
-- CHECK 29 refused: family call about another person's alert
insert into conversations(person_id,event_id,purpose,other_number,state) values(1,2,'tell_family','+919000000005','queued');
-- CHECK 30 accepted: family call for a red alert
insert into conversations(person_id,event_id,purpose,other_number,state,result) values(1,1,'tell_family','+919000000005','ended','no_answer');
-- CHECK 31 refused: the same try of that alert twice
insert into conversations(person_id,event_id,purpose,other_number,state) values(1,1,'tell_family','+919000000005','queued');
-- CHECK 32 refused: asking her with no errand
insert into conversations(person_id,purpose,other_number,state) values(1,'ask_elder','+919000000001','queued');
-- CHECK 33 accepted: one call telling her two things
with c as (insert into conversations(person_id,purpose,other_number,state) values(1,'tell_elder','+919000000001','queued') returning id) insert into topics(conversation_id,person_id,errand_id,reminder_id) select id,1,1,null::bigint from c union all select id,1,null,1 from c;
-- CHECK 34 refused: a topic from another person
insert into topics(conversation_id,person_id,reminder_id) select max(id),1,2 from conversations;
-- CHECK 35 refused: an empty topic
insert into topics(conversation_id,person_id) select max(id),1 from conversations;
-- CHECK 36 refused: a fourth lookup
update conversations set lookups=4 where id=1;
-- CHECK 37 accepted: a deferred wake-up
insert into wakeups(person_id,reason,dedupe_key,due_at) values(1,'deferred','d1',now());
-- CHECK 38 refused: a second deferred wake-up for her
insert into wakeups(person_id,reason,dedupe_key,due_at) values(1,'deferred','d2',now());
-- CHECK 39 accepted: a scheduled wake-up
insert into wakeups(person_id,errand_id,reason,dedupe_key,due_at) values(1,1,'scheduled','s1',now());
-- CHECK 40 refused: a second scheduled wake-up for one errand
insert into wakeups(person_id,errand_id,reason,dedupe_key,due_at) values(1,1,'scheduled','s2',now());
-- CHECK 41 accepted: one running wake-up
insert into wakeups(person_id,reason,dedupe_key,due_at,status) values(1,'daily_review','r1',now(),'running');
-- CHECK 42 refused: a second running wake-up for her
insert into wakeups(person_id,reason,dedupe_key,due_at,status) values(1,'daily_review','r2',now(),'running');
-- CHECK 43 refused: editing a consent
update consents set shared_fields='{address}';
-- CHECK 44 refused: deleting history
delete from events;
-- CHECK 45 refused: asking another person about her offer
insert into conversations(person_id,errand_id,offer_id,purpose,other_number,state,result) values(2,2,1,'ask_elder','+919000000009','ended','connected');
-- CHECK 46 refused: consent from a call nobody answered
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores,created_at) values(2,1,1,3,'{}','{}',now());
-- CHECK 47 refused: consent from a call that never ended
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores,created_at) values(2,1,1,4,'{}','{}',now());
-- CHECK 48 refused: consent without the time it was given
insert into consents(offer_id,errand_id,contact_id,conversation_id,evidence,scores) values(2,1,1,6,'{}','{}');
-- CHECK 49 refused: a commit call for another errand using this commitment
insert into conversations(person_id,errand_id,contact_id,commitment_id,purpose,other_number,state,result) select 1,(select max(id) from errands where kind='general'),1,id,'commit','+919000000002','ended','connected' from commitments;
-- CHECK 50 refused: an offer from another person's contact
insert into offers(person_id,errand_id,contact_id,kind,what) values(1,1,3,'booking','x');
-- CHECK 51 refused: an offer from another person's call
insert into offers(person_id,errand_id,contact_id,conversation_id,kind,what) values(1,1,1,5,'booking','x');
-- CHECK 52 refused: an offer whose person does not own the errand
insert into offers(person_id,errand_id,contact_id,kind,what) values(2,1,3,'booking','x');
-- CHECK 53 refused: history about another person's errand
insert into events(person_id,errand_id,kind,text) values(1,2,'k','t');
-- CHECK 54 refused: history about another person's call
insert into events(person_id,conversation_id,kind,text) values(1,5,'k','t');
-- CHECK 55 refused: history about an errand without its person
insert into events(errand_id,kind,text) values(1,'k','t');
-- CHECK 56 accepted: history about her own errand and call
insert into events(person_id,errand_id,conversation_id,kind,text) values(1,1,1,'k','t');
-- CHECK 57 accepted: history about a call, for the operator only
insert into events(conversation_id,kind,text) values(5,'k','t');
-- CHECK 58 refused: a request from another person's call
insert into requests(person_id,channel,from_role,trust,text,conversation_id) values(1,'phone','person','verified','t',5);
-- CHECK 59 refused: memory from another person's call
insert into memory(person_id,kind,key,value,source,source_conversation_id) values(1,'fact','k','v','conversation',5);
-- CHECK 60 refused: a wake-up from another person's call
insert into wakeups(person_id,conversation_id,reason,dedupe_key,due_at) values(1,5,'conversation_ended','c1',now());
-- CHECK 61 refused: usage for another person's errand
insert into usage(person_id,errand_id,what,model,latency_ms) values(1,2,'decide','m',1);
-- CHECK 62 refused: usage for another person's call
insert into usage(person_id,conversation_id,what,model,latency_ms) values(1,5,'read','m',1);
-- CHECK 63 accepted: usage for the other person
insert into usage(person_id,what,model,latency_ms) values(2,'decide','m',1);
-- CHECK 64 refused: a decision in another person's wake-up
insert into decisions(wakeup_id,person_id,step,input_summary,offered,tool,arguments,allowed) select id,2,1,'{}','[]','t','{}',true from wakeups where dedupe_key='r1';
-- CHECK 65 refused: a decision about another person's errand
insert into decisions(wakeup_id,person_id,errand_id,step,input_summary,offered,tool,arguments,allowed) select id,1,2,1,'{}','[]','t','{}',true from wakeups where dedupe_key='r1';
-- CHECK 66 refused: a decision with another person's usage
insert into decisions(wakeup_id,person_id,step,input_summary,offered,tool,arguments,allowed,usage_id) select id,1,1,'{}','[]','t','{}',true,(select max(id) from usage where person_id=2) from wakeups where dedupe_key='r1';
