CREATE TABLE suites(id UUID PRIMARY KEY,name TEXT NOT NULL,definition JSONB NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE runs(id UUID PRIMARY KEY,suite_id UUID NOT NULL REFERENCES suites(id),name TEXT NOT NULL,configs JSONB NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE jobs(id UUID PRIMARY KEY,run_id UUID NOT NULL REFERENCES runs(id),variant TEXT NOT NULL,case_id TEXT NOT NULL,payload JSONB NOT NULL,status TEXT NOT NULL DEFAULT 'pending' CHECK(status IN ('pending','leased','completed','dead')),lease_token UUID,lease_until TIMESTAMPTZ,attempts INT NOT NULL DEFAULT 0,UNIQUE(run_id,variant,case_id));
CREATE INDEX claim_jobs ON jobs(status,lease_until);
CREATE TABLE results(job_id UUID PRIMARY KEY REFERENCES jobs(id),body JSONB NOT NULL,created_at TIMESTAMPTZ NOT NULL DEFAULT now());
CREATE TABLE outbox(job_id UUID PRIMARY KEY REFERENCES jobs(id),sent_at TIMESTAMPTZ);
