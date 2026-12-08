-- Optional self-reported impact. NULL leaves existing entries unreported.
ALTER TABLE public.daily_logs
    ADD COLUMN IF NOT EXISTS daily_impact VARCHAR(8)
    CONSTRAINT ck_daily_logs_daily_impact CHECK (daily_impact IN ('none', 'some', 'major'));
