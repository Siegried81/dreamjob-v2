-- ===========================================================================
-- One vacancy row per posting repeated by job alerts (FR-184)
--
-- An alert carries no posting date, so ``posted_at`` is the e-mail's own date
-- and the week in ``dedup_key`` changes with every repeat. The writer's fuzzy
-- comparison only read the rows collected in the last 7 days, so a posting
-- repeated later became a second vacancy and a second opportunity (247 rows on
-- the installed database). The writer now also looks the URL up at any age
-- (pipeline/knowledge_base.py); this folds the rows stored before that.
--
-- Only rows from ``alert.*`` with the same URL, employer, title and location
-- are folded: an ATS can list different jobs under one URL. The newest row
-- survives, and what points at the others moves as in migration 160.
-- ===========================================================================

CREATE TEMP TABLE vacancy_dedup_fold AS
SELECT id AS old_id,
       FIRST_VALUE(id) OVER (
           PARTITION BY source_url, company_id, title, COALESCE(location, '')
           ORDER BY collected_at DESC, id DESC) AS keep_id
  FROM vacancy
 WHERE source_adapter LIKE 'alert.%' AND source_url <> '' AND company_id IS NOT NULL;

DELETE FROM vacancy_dedup_fold WHERE old_id = keep_id;

-- The opportunities someone acted on: a status, selection, pin, rank or tag,
-- or something built on them. The child tables cascade, so this is checked.
CREATE TEMP TABLE vacancy_dedup_acted AS
SELECT id FROM opportunity
 WHERE user_status <> 'new' OR selected = 1 OR pinned = 1
    OR manual_rank IS NOT NULL OR tags IS NOT NULL
    OR id IN (SELECT opportunity_id FROM application_package)
    OR id IN (SELECT opportunity_id FROM pipeline_card)
    OR id IN (SELECT opportunity_id FROM apply_selection)
    OR id IN (SELECT opportunity_id FROM introduction_path)
    OR id IN (SELECT opportunity_id FROM mock_interview_session)
    OR id IN (SELECT opportunity_id FROM negotiation_brief)
    OR id IN (SELECT opportunity_id FROM interview_appointment)
    OR id IN (SELECT opportunity_id FROM manual_response);

-- A campaign may hold one opportunity per vacancy (``idx_opp_campaign_vacancy``)
-- and a posting can have several rows, so one opportunity per campaign keeps
-- the link: one someone acted on, else the surviving row's own, else the
-- newest. The others are twins.
CREATE TEMP TABLE vacancy_dedup_twin AS
SELECT opportunity_id FROM (
    SELECT o.id AS opportunity_id,
           ROW_NUMBER() OVER (
               PARTITION BY o.campaign_id, COALESCE(f.keep_id, o.vacancy_id)
               ORDER BY o.id IN (SELECT id FROM vacancy_dedup_acted) DESC,
                        f.keep_id IS NULL DESC,
                        o.created_at DESC, o.id DESC) AS place
      FROM opportunity o
      LEFT JOIN vacancy_dedup_fold f ON f.old_id = o.vacancy_id
     WHERE f.old_id IS NOT NULL
        OR o.vacancy_id IN (SELECT keep_id FROM vacancy_dedup_fold))
 WHERE place > 1;

DELETE FROM opportunity
 WHERE id IN (SELECT opportunity_id FROM vacancy_dedup_twin)
   AND id NOT IN (SELECT id FROM vacancy_dedup_acted);

DELETE FROM embedding
 WHERE entity_type = 'opportunity'
   AND entity_id IN (SELECT opportunity_id FROM vacancy_dedup_twin)
   AND entity_id NOT IN (SELECT id FROM opportunity);

-- Every other opportunity of an older row follows it to the surviving row.
-- A second twin someone acted on stays where it is and loses the link on delete.
UPDATE opportunity
   SET vacancy_id = (SELECT keep_id FROM vacancy_dedup_fold WHERE old_id = opportunity.vacancy_id)
 WHERE vacancy_id IN (SELECT old_id FROM vacancy_dedup_fold)
   AND id NOT IN (SELECT opportunity_id FROM vacancy_dedup_twin);

UPDATE provenance
   SET entity_id = (SELECT keep_id FROM vacancy_dedup_fold WHERE old_id = provenance.entity_id)
 WHERE entity_type = 'vacancy'
   AND entity_id IN (SELECT old_id FROM vacancy_dedup_fold);

DELETE FROM embedding
 WHERE entity_type = 'vacancy'
   AND entity_id IN (SELECT old_id FROM vacancy_dedup_fold);

-- The one field an older alert may hold and the newest may lack.
UPDATE vacancy
   SET work_arrangement = (
       SELECT v.work_arrangement FROM vacancy v
         JOIN vacancy_dedup_fold f ON f.old_id = v.id
        WHERE f.keep_id = vacancy.id AND v.work_arrangement <> ''
        ORDER BY v.collected_at DESC LIMIT 1)
 WHERE COALESCE(work_arrangement, '') = ''
   AND id IN (SELECT keep_id FROM vacancy_dedup_fold);

DELETE FROM vacancy WHERE id IN (SELECT old_id FROM vacancy_dedup_fold);

DROP TABLE vacancy_dedup_twin;
DROP TABLE vacancy_dedup_acted;
DROP TABLE vacancy_dedup_fold;
