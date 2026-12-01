-- Explicit, owner-signed additional topics. Historical single-topic settings
-- retain precisely their previous JSON shape and signature.
ALTER TABLE app.sa_notification_versions
    DROP CONSTRAINT sa_notification_versions_settings_check,
    ADD CONSTRAINT sa_notification_versions_settings_check CHECK (
        jsonb_typeof(settings)='object' AND octet_length(settings::text)<=16384
        AND settings ?& ARRAY['enabled','policy_id','policy_revision','policy_sha256',
            'profile_sha256','destination','content_classes','cooldown_seconds',
            'aggregation_seconds','ttl_seconds','valid_from','valid_until']
        AND settings-ARRAY['enabled','policy_id','policy_revision','policy_sha256',
            'profile_sha256','destination','additional_destinations','content_classes',
            'cooldown_seconds','aggregation_seconds','ttl_seconds','valid_from','valid_until']='{}'::jsonb
        AND (NOT settings ? 'additional_destinations' OR
             (jsonb_typeof(settings->'additional_destinations')='array'
              AND jsonb_array_length(settings->'additional_destinations') BETWEEN 1 AND 19))
    );
ALTER TABLE app.sa_notification_intents
    DROP CONSTRAINT sa_notification_intents_content_class_check,
    ADD CONSTRAINT sa_notification_intents_content_class_check CHECK(content_class IN
        ('verified_result','necessary_question','review_available','critical_fault',
         'coding_admission','coding_result'));
