-- Migration 0011: Authoritative per-user Care AI consent & allowed categories

CREATE TABLE IF NOT EXISTS public.care_consents (
    user_id UUID PRIMARY KEY REFERENCES public.profiles(user_id) ON DELETE CASCADE,
    consent_granted BOOLEAN NOT NULL DEFAULT FALSE,
    allowed_categories JSONB NOT NULL DEFAULT '[]'::jsonb,
    consent_version VARCHAR(32) NOT NULL DEFAULT 'v1',
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    revoked_at TIMESTAMPTZ
);

ALTER TABLE public.care_consents ENABLE ROW LEVEL SECURITY;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_policies
        WHERE schemaname = 'public'
          AND tablename = 'care_consents'
          AND policyname = 'care_consents_user_isolation'
    ) THEN
        CREATE POLICY care_consents_user_isolation ON public.care_consents
            USING (auth.uid() = user_id)
            WITH CHECK (auth.uid() = user_id);
    END IF;
END $$;
