CREATE TABLE `project` (
          `id` text PRIMARY KEY,
          `worktree` text NOT NULL,
          `vcs` text,
          `name` text,
          `icon_url` text,
          `icon_url_override` text,
          `icon_color` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_initialized` integer,
          `sandboxes` text NOT NULL,
          `commands` text
        , `time_active` integer DEFAULT 0 NOT NULL, `time_archived` integer);
INSERT INTO project VALUES('91132f59eecf388991a66ba49b7e1a35470c7210', '/work/opencode/suite/proj', 'git', NULL, NULL, NULL, NULL, 1798542747564, 1798542751196, NULL, '[]', NULL, 1798542753260, NULL);
INSERT INTO project VALUES('global', '/', NULL, NULL, NULL, NULL, NULL, 1798542753189, 1798542753189, NULL, '[]', NULL, 1798542753189, NULL);
CREATE TABLE `message` (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_message_session_id_session_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session`(`id`) ON DELETE CASCADE
        );
INSERT INTO message VALUES('msg_2c18068eb001JBWLaiYE7Ec73A', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542747883, 1798542748434, '{"role":"user","time":{"created":1798542747883},"agent":"build","model":{"providerID":"opencode","modelID":"muse-ember-1.1-free"},"summary":{"diffs":[]}}');
INSERT INTO message VALUES('msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542748333, 1798542750541, '{"parentID":"msg_2c18068eb001JBWLaiYE7Ec73A","role":"assistant","mode":"build","agent":"build","path":{"cwd":"/work/opencode/suite/proj","root":"/work/opencode/suite/proj"},"cost":0,"tokens":{"total":7698,"input":118,"output":8,"reasoning":32,"cache":{"write":0,"read":7540}},"modelID":"muse-ember-1.1-free","providerID":"opencode","time":{"created":1798542748333,"completed":1798542750541},"finish":"stop"}');
INSERT INTO message VALUES('msg_2c18076b3001befb5qlAIhUNx7', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542751411, 1798542751908, '{"role":"user","time":{"created":1798542751411},"agent":"build","model":{"providerID":"opencode","modelID":"muse-ember-1.1-free"},"summary":{"diffs":[]}}');
INSERT INTO message VALUES('msg_2c1807868001atfMBnRmCJ2V6K', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542751848, 1798542752846, '{"parentID":"msg_2c18076b3001befb5qlAIhUNx7","role":"assistant","mode":"build","agent":"build","path":{"cwd":"/work/opencode/suite/proj","root":"/work/opencode/suite/proj"},"cost":0,"tokens":{"total":7678,"input":118,"output":8,"reasoning":12,"cache":{"write":0,"read":7540}},"modelID":"muse-ember-1.1-free","providerID":"opencode","time":{"created":1798542751848,"completed":1798542752846},"finish":"stop"}');
CREATE TABLE `part` (
          `id` text PRIMARY KEY,
          `message_id` text NOT NULL,
          `session_id` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_part_message_id_message_id_fk` FOREIGN KEY (`message_id`) REFERENCES `message`(`id`) ON DELETE CASCADE
        );
INSERT INTO part VALUES('prt_2c18068ef0010fp1nPLNg7Dt9j', 'msg_2c18068eb001JBWLaiYE7Ec73A', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542747890, 1798542747891, '{"type":"text","text":"\"Reply with the word keep. Do not use tools.\""}');
INSERT INTO part VALUES('prt_2c180731c001AvPAzFxm2aiWFJ', 'msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542750492, 1798542750493, '{"snapshot":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","type":"step-start"}');
INSERT INTO part VALUES('prt_2c180731e001sXRXpgtiIyPzrc', 'msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542750494, 1798542750497, '{"type":"reasoning","text":"","time":{"start":1798542750494,"end":1798542750496},"metadata":{"openai":{"itemId":"rs_6b33959d8292b168806c443d:rs_01a2c1806f427161917c38da175fed87","reasoningEncryptedContent":"Q-PaDgGHzUA-ARrCGqbgtFKOdAHdfE1GlSmmWMkD50RSKWXQLZdkYamSlYlvXMfh"}}}');
INSERT INTO part VALUES('prt_2c1807322001LR4YcOEBDiuAZw', 'msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542750498, 1798542750501, '{"type":"text","text":"keep","time":{"start":1798542750498,"end":1798542750501},"metadata":{"openai":{"itemId":"msg_01a2c1806faf72878f994e8c63239dae"}}}');
INSERT INTO part VALUES('prt_2c180733e001EjC1sZvqQ358Ow', 'msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 1798542750526, 1798542750527, '{"reason":"stop","snapshot":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","type":"step-finish","tokens":{"total":7698,"input":118,"output":8,"reasoning":32,"cache":{"write":0,"read":7540}},"cost":0}');
INSERT INTO part VALUES('prt_2c18076b7001DcDqBxhJH3c01x', 'msg_2c18076b3001befb5qlAIhUNx7', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542751418, 1798542751420, '{"type":"text","text":"\"Reply with the word drop. Do not use tools.\""}');
INSERT INTO part VALUES('prt_2c1807c100012gLmihidjHAqPh', 'msg_2c1807868001atfMBnRmCJ2V6K', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542752784, 1798542752785, '{"snapshot":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","type":"step-start"}');
INSERT INTO part VALUES('prt_2c1807c11001Id080KKbp2IA5R', 'msg_2c1807868001atfMBnRmCJ2V6K', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542752786, 1798542752805, '{"type":"reasoning","text":"","time":{"start":1798542752786,"end":1798542752804},"metadata":{"openai":{"itemId":"rs_6b3395a05559407146ab4aaf:rs_01a2c1807b8f72e19c84874d24ce21b7","reasoningEncryptedContent":"Q-PaDgHACd3UT0hkpXxnhsHQ8s4JQR5HI8Fi31X9J9fPMvJp9SZC_OABxdVI4d8c"}}}');
INSERT INTO part VALUES('prt_2c1807c300017TxH29q0fAW04O', 'msg_2c1807868001atfMBnRmCJ2V6K', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542752816, 1798542752820, '{"type":"text","text":"drop","time":{"start":1798542752816,"end":1798542752819},"metadata":{"openai":{"itemId":"msg_01a2c1807bb772b8b54312572c51fd22"}}}');
INSERT INTO part VALUES('prt_2c1807c43001yyab4cRdnRacq3', 'msg_2c1807868001atfMBnRmCJ2V6K', 'ses_d3e7f8963ffeZPkCkYycf5bfBB', 1798542752835, 1798542752836, '{"reason":"stop","snapshot":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","type":"step-finish","tokens":{"total":7678,"input":118,"output":8,"reasoning":12,"cache":{"write":0,"read":7540}},"cost":0}');
CREATE TABLE `session` (
          `id` text PRIMARY KEY,
          `project_id` text NOT NULL,
          `workspace_id` text,
          `parent_id` text,
          `slug` text NOT NULL,
          `directory` text NOT NULL,
          `path` text,
          `title` text NOT NULL,
          `version` text NOT NULL,
          `share_url` text,
          `summary_additions` integer,
          `summary_deletions` integer,
          `summary_files` integer,
          `summary_diffs` text,
          `metadata` text,
          `cost` real DEFAULT 0 NOT NULL,
          `tokens_input` integer DEFAULT 0 NOT NULL,
          `tokens_output` integer DEFAULT 0 NOT NULL,
          `tokens_reasoning` integer DEFAULT 0 NOT NULL,
          `tokens_cache_read` integer DEFAULT 0 NOT NULL,
          `tokens_cache_write` integer DEFAULT 0 NOT NULL,
          `revert` text,
          `permission` text,
          `agent` text,
          `model` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_compacting` integer,
          `time_archived` integer,
          CONSTRAINT `fk_session_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
        );
INSERT INTO session VALUES('ses_d3e7f972bffeSQAl3qK9e51nSp', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, NULL, 'lucky-moon', '/work/opencode/suite/proj', '', 'Reply with word keep', '1.19.6', NULL, 0, 0, 0, NULL, NULL, 0.0, 118, 8, 32, 7540, 0, NULL, '[{"permission":"question","pattern":"*","action":"deny"},{"permission":"plan_enter","pattern":"*","action":"deny"},{"permission":"plan_exit","pattern":"*","action":"deny"}]', 'build', '{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"}', 1798542747860, 1798542750545, NULL, NULL);
INSERT INTO session VALUES('ses_d3e7f8963ffeZPkCkYycf5bfBB', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, NULL, 'crisp-moon', '/work/opencode/suite/proj', '', 'Reply with word drop', '1.19.6', NULL, 0, 0, 0, NULL, NULL, 0.0, 118, 8, 12, 7540, 0, NULL, '[{"permission":"question","pattern":"*","action":"deny"},{"permission":"plan_enter","pattern":"*","action":"deny"},{"permission":"plan_exit","pattern":"*","action":"deny"}]', 'build', '{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"}', 1798542751388, 1798542752850, NULL, NULL);
CREATE TABLE `kv` (
          `key` text PRIMARY KEY,
          `value` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
INSERT INTO kv VALUES('migration.v1-v2', '{"phase":"completed"}', 1798542753189, 1798542753221);
INSERT INTO kv VALUES('project.icon.discovery_version', '2', 1798542753239, 1798542753239);
CREATE TABLE `session_v2` (
          `id` text PRIMARY KEY,
          `project_id` text NOT NULL,
          `workspace_id` text,
          `parent_id` text,
          `fork_session_id` text,
          `fork_boundary` text,
          `slug` text NOT NULL,
          `directory` text NOT NULL,
          `path` text,
          `title` text,
          `version` text NOT NULL,
          `share_url` text,
          `summary_additions` integer,
          `summary_deletions` integer,
          `summary_files` integer,
          `summary_diffs` text,
          `metadata` text,
          `cost` real DEFAULT 0 NOT NULL,
          `tokens_input` integer DEFAULT 0 NOT NULL,
          `tokens_output` integer DEFAULT 0 NOT NULL,
          `tokens_reasoning` integer DEFAULT 0 NOT NULL,
          `tokens_cache_read` integer DEFAULT 0 NOT NULL,
          `tokens_cache_write` integer DEFAULT 0 NOT NULL,
          `revert` text,
          `permission` text,
          `agent` text,
          `model` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `time_compacting` integer,
          `time_archived` integer,
          `time_suspended` integer, `resume_attempts` integer DEFAULT 0 NOT NULL, `time_idle` integer, `time_viewed` integer, `idle_outcome` text, `time_busy` integer, `doorbell` integer DEFAULT false NOT NULL,
          CONSTRAINT `fk_session_v2_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_v2 VALUES('ses_d3e7f972bffeSQAl3qK9e51nSp', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, NULL, NULL, NULL, 'lucky-moon', '/work/opencode/suite/proj', '', 'Reply with word keep', '1.19.6', NULL, 0, 0, 0, NULL, NULL, 0.0, 118, 8, 32, 7540, 0, NULL, NULL, 'build', '{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"}', 1798542747860, 1798542750545, NULL, NULL, NULL, 0, NULL, NULL, NULL, NULL, 0);
CREATE TABLE "session_message" (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `type` text NOT NULL,
          `seq` integer NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_session_message_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_message VALUES('msg_2c18068eb001JBWLaiYE7Ec73A', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 'user', 0, 1798542747883, 1798542748434, '{"text":"\"Reply with the word keep. Do not use tools.\"","time":{"created":1798542747883}}');
INSERT INTO session_message VALUES('msg_2c1806aad001PBGmxB0N2hRS4G', 'ses_d3e7f972bffeSQAl3qK9e51nSp', 'assistant', 1, 1798542748333, 1798542750541, '{"agent":"build","model":{"providerID":"opencode","id":"muse-ember-1.1-free","variant":"default"},"content":[{"type":"reasoning","text":"","native":{"openai":{"itemId":"rs_6b33959d8292b168806c443d:rs_01a2c1806f427161917c38da175fed87","reasoningEncryptedContent":"Q-PaDgGHzUA-ARrCGqbgtFKOdAHdfE1GlSmmWMkD50RSKWXQLZdkYamSlYlvXMfh"}},"time":{"created":1798542750494,"completed":1798542750496}},{"type":"text","text":"keep","native":{"openai":{"itemId":"msg_01a2c1806faf72878f994e8c63239dae"}}}],"snapshot":{"start":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3","end":"e808e7b208b4f0b4393ae3a229e07a712ed98bc3"},"finish":"stop","cost":0,"tokens":{"input":118,"output":8,"reasoning":32,"cache":{"read":7540,"write":0}},"time":{"created":1798542748333,"completed":1798542750541}}');
CREATE TABLE `blob` (
          `hash` text PRIMARY KEY,
          `mime` text NOT NULL,
          `bytes` integer NOT NULL,
          `width` integer,
          `height` integer,
          `data` blob NOT NULL,
          `time_created` integer NOT NULL
        );
CREATE TABLE `session_part` (
          `message_id` text NOT NULL,
          `session_id` text NOT NULL,
          `ordinal` integer NOT NULL,
          `type` text NOT NULL,
          `call_id` text,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `session_part_pk` PRIMARY KEY(`message_id`, `ordinal`),
          CONSTRAINT `fk_session_part_message_id_session_message_id_fk` FOREIGN KEY (`message_id`) REFERENCES `session_message`(`id`) ON DELETE CASCADE,
          CONSTRAINT `fk_session_part_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
