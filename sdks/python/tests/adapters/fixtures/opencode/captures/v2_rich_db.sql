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
          `time_active` integer DEFAULT 0 NOT NULL,
          `time_archived` integer,
          `sandboxes` text NOT NULL,
          `commands` text
        );
INSERT INTO project VALUES('91132f59eecf388991a66ba49b7e1a35470c7210', '/work/opencode/suite/proj', 'git', NULL, NULL, NULL, NULL, 1798541660801, 1798541660801, NULL, 1798541660818, NULL, '[]', NULL);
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
          `time_busy` integer,
          `time_idle` integer,
          `time_viewed` integer,
          `idle_outcome` text,
          `time_compacting` integer,
          `time_archived` integer,
          `time_suspended` integer,
          `resume_attempts` integer DEFAULT 0 NOT NULL,
          `doorbell` integer DEFAULT false NOT NULL,
          CONSTRAINT `fk_session_v2_project_id_project_id_fk` FOREIGN KEY (`project_id`) REFERENCES `project`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_v2 VALUES('ses_d3e902d57ffeT7WrPR5XnpmAo7', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, NULL, NULL, NULL, 'playful-lagoon', '/work/opencode/suite/proj', '', 'Writing notes.txt from README.md', '2.6.7', NULL, NULL, NULL, NULL, NULL, NULL, 0.0, 2487, 627, 448, 61728, 0, NULL, NULL, NULL, '{"id":"muse-ember-1.1-free","providerID":"opencode"}', 1798541660850, 1798541670175, 1798541669267, 1798541670180, NULL, 'succeeded', NULL, NULL, NULL, 0, 0);
INSERT INTO session_v2 VALUES('ses_d3e9012c4ffeT6er3AzUrzyVv2', '91132f59eecf388991a66ba49b7e1a35470c7210', NULL, 'ses_d3e902d57ffeT7WrPR5XnpmAo7', NULL, NULL, 'proud-planet', '/work/opencode/suite/proj', '', 'Summarize calc.py', '2.6.7', NULL, NULL, NULL, NULL, NULL, NULL, 0.0, 446, 103, 41, 13544, 0, NULL, NULL, 'general', '{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"}', 1798541667645, 1798541669256, 1798541667653, 1798541669260, NULL, 'succeeded', NULL, NULL, NULL, 0, 0);
CREATE TABLE `session_message` (
          `id` text PRIMARY KEY,
          `session_id` text NOT NULL,
          `type` text NOT NULL,
          `seq` integer NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL,
          `data` text NOT NULL,
          CONSTRAINT `fk_session_message_session_id_session_v2_id_fk` FOREIGN KEY (`session_id`) REFERENCES `session_v2`(`id`) ON DELETE CASCADE
        );
INSERT INTO session_message VALUES('msg_2c16fd2b90015eb6i5X6WeZSDi', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'user', 4, 1798541661314, 1798541661315, '{"time":{"created":1798541661314},"text":"Use the attached files. Read README.md. Write notes.txt containing alpha and beta on separate lines. Edit notes.txt and replace beta with gamma. Run the shell command: echo failing >&2; exit 3. Then start a subagent to summarize calc.py. Then reply that the work is done.\n\n<file name=\"note.txt\">\nalpha\ngamma\n\n</file>","files":[{"data":"iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAEElEQVR4nGP4z8AARwzEcQCukw/x0F8jngAAAABJRU5ErkJggg==","mime":"image/png","source":{"type":"inline"},"name":"dot.png"}]}');
INSERT INTO session_message VALUES('msg_2c16fd48f001zJjUtbQ6Hz3H1l', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 5, 1798541661331, 1798541663096, '{"time":{"created":1798541661331,"firstToken":1798541662769,"streamed":1798541663084,"completed":1798541663095},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"6f3d261e3b39ea87a635ed873664b5c01057f822","end":"6f3d261e3b39ea87a635ed873664b5c01057f822","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b33915e4b1d9604ddd14973"},"cost":0,"tokens":{"input":151,"output":88,"reasoning":84,"cache":{"read":7156,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fdb83001eyowILXRaQGet7', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 19, 1798541663111, 1798541663836, '{"time":{"created":1798541663111,"firstToken":1798541663790,"streamed":1798541663821,"completed":1798541663835},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"6f3d261e3b39ea87a635ed873664b5c01057f822","end":"6f3d261e3b39ea87a635ed873664b5c01057f822","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b33915f072dca422a0c490b"},"cost":0,"tokens":{"input":246,"output":138,"reasoning":10,"cache":{"read":7284,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fde65001uHuBMSpICuhJcg', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 37, 1798541663848, 1798541664573, '{"time":{"created":1798541663848,"firstToken":1798541664540,"streamed":1798541664551,"completed":1798541664572},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"6f3d261e3b39ea87a635ed873664b5c01057f822","end":"f4435dea1aead072d27399b840af973811920ce7","files":["notes.txt"]},"finish":"tool-calls","native":{"responseId":"resp_6b339160fc70fc95da684c2f"},"cost":0,"tokens":{"input":388,"output":65,"reasoning":10,"cache":{"read":7412,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fe146001NJTzUf37XI35TN', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 47, 1798541664585, 1798541665266, '{"time":{"created":1798541664585,"firstToken":1798541665210,"streamed":1798541665249,"completed":1798541665266},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"f4435dea1aead072d27399b840af973811920ce7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":["notes.txt"]},"finish":"tool-calls","native":{"responseId":"resp_6b339161e6f361b2541245d8"},"cost":0,"tokens":{"input":105,"output":78,"reasoning":5,"cache":{"read":7796,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fe3fc001HCF9MHF7z4yQSJ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 57, 1798541665279, 1798541666541, '{"time":{"created":1798541665279,"firstToken":1798541666444,"streamed":1798541666457,"completed":1798541666540},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b339162709bf5698288450a"},"cost":0,"tokens":{"input":214,"output":54,"reasoning":12,"cache":{"read":7796,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fe8f6001F5ThyZFx0BwpHQ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 67, 1798541666554, 1798541667677, '{"time":{"created":1798541666554,"firstToken":1798541667631,"streamed":1798541667640,"completed":1798541667677},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b339162aa78d172dfa44353"},"cost":0,"tokens":{"input":180,"output":106,"reasoning":8,"cache":{"read":7924,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fed3f002nMi843MrZuztN0', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 'user', 4, 1798541667662, 1798541667662, '{"time":{"created":1798541667662},"text":"You are a subagent spawned by another session.\nRead calc.py in /work/opencode/suite/proj and summarize what it does in one or two sentences. Return only the summary."}');
INSERT INTO session_message VALUES('msg_2c16fed52001hJWPtZj9PxROJg', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 'assistant', 5, 1798541667669, 1798541668346, '{"time":{"created":1798541667669,"firstToken":1798541668240,"streamed":1798541668341,"completed":1798541668346},"agent":"general","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"tool-calls","native":{"responseId":"resp_6b3391649f25b61e9be7422d"},"cost":0,"tokens":{"input":268,"output":78,"reasoning":32,"cache":{"read":6644,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16fed65001isg6mHIntk3q7F', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 77, 1798541667689, 1798541668827, '{"time":{"created":1798541667689,"firstToken":1798541668813,"streamed":1798541668821,"completed":1798541668826},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"stop","native":{"responseId":"resp_6b33916440b3a1404a9b435b"},"cost":0,"tokens":{"input":309,"output":54,"reasoning":199,"cache":{"read":8052,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16ff1e00017pHQWnQ12pkc5V', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'idle', 85, 1798541668832, 1798541668833, '{"time":{"created":1798541668832},"outcome":"succeeded"}');
INSERT INTO session_message VALUES('msg_2c16ff003001UevI98s1F2bNTK', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 'assistant', 17, 1798541668358, 1798541669257, '{"time":{"created":1798541668358,"firstToken":1798541669244,"streamed":1798541669251,"completed":1798541669256},"agent":"general","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"stop","native":{"responseId":"resp_6b3391644a30304d457b488b"},"cost":0,"tokens":{"input":178,"output":25,"reasoning":9,"cache":{"read":6900,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16ff38c001P5Ix93jIVcdRW0', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 'idle', 25, 1798541669260, 1798541669261, '{"time":{"created":1798541669260},"outcome":"succeeded"}');
INSERT INTO session_message VALUES('msg_2c16fed42001sW33DvsuKax5k3', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'synthetic', 88, 1798541669273, 1798541669274, '{"metadata":{"source":"subagent","childID":"ses_d3e9012c4ffeT6er3AzUrzyVv2","agent":"General","state":"completed"},"time":{"created":1798541669273},"text":"<background-result kind=\"subagent\" sessionID=\"ses_d3e9012c4ffeT6er3AzUrzyVv2\" state=\"completed\" description=\"Summarize calc.py\">\nIt defines an `add` function that returns the sum of its two arguments.\n</background-result>","description":"Summarize calc.py"}');
INSERT INTO session_message VALUES('msg_2c16ff39e0014bAmH8z4SP3wJX', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'assistant', 89, 1798541669281, 1798541670176, '{"time":{"created":1798541669281,"firstToken":1798541670078,"streamed":1798541670170,"completed":1798541670175},"agent":"build","model":{"id":"muse-ember-1.1-free","providerID":"opencode","variant":"default"},"content":[],"snapshot":{"start":"b62951d6b18a0645b41ae3c911111e09d7e628f7","end":"b62951d6b18a0645b41ae3c911111e09d7e628f7","files":[]},"finish":"stop","native":{"responseId":"resp_6b3391651bee86a657fe45da"},"cost":0,"tokens":{"input":377,"output":31,"reasoning":31,"cache":{"read":8308,"write":0}}}');
INSERT INTO session_message VALUES('msg_2c16ff724001RZO5728lpPKHkj', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 'idle', 97, 1798541670180, 1798541670181, '{"time":{"created":1798541670180},"outcome":"succeeded"}');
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
INSERT INTO session_part VALUES('msg_2c16fd48f001zJjUtbQ6Hz3H1l', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541662771, 1798541662897, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b33915e4b1d9604ddd14973:rs_01a2c16fd95b744f9f2c157774852647","reasoningEncryptedContent":"Q-PaDgGUbNDDgbqlhTibvr-cQL2ThcbTwW57dDN4jyJmG5buydbGaH_o_Yczbv6y"},"time":{"created":1798541662771,"completed":1798541662897}}');
INSERT INTO session_part VALUES('msg_2c16fd48f001zJjUtbQ6Hz3H1l', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'text', NULL, 1798541662993, 1798541662995, '{"type":"text","text":"Doing exactly that sequence — reading README, creating/editing notes.txt, running the failing command, and launching a calc.py summarizer.","native":{"itemId":"rs_01a2c16fda3f74e1ba4dc153dca8818f","phase":"commentary"}}');
INSERT INTO session_part VALUES('msg_2c16fd48f001zJjUtbQ6Hz3H1l', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 2, 'tool', 'call_01a2c16fda64710591b47b15390f8619', 1798541662997, 1798541663087, '{"type":"tool","id":"call_01a2c16fda64710591b47b15390f8619","name":"read","executed":false,"native":{"itemId":"fc_01a2c16fda64710591b47b15390f8619"},"state":{"status":"completed","input":{"path":"/work/opencode/suite/proj"},"content":[{"type":"text","text":"Read directory /work/opencode/suite/proj, entries 1-5\n.git/\ncalc.py\ndot.png\nnote.txt\nREADME.md"}],"metadata":{"truncated":false}},"time":{"created":1798541662997,"ran":1798541663079,"completed":1798541663087}}');
INSERT INTO session_part VALUES('msg_2c16fdb83001eyowILXRaQGet7', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541663791, 1798541663793, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b33915f072dca422a0c490b:rs_01a2c16fdcf976b3af9c63e41c37bc85","reasoningEncryptedContent":"Q-PaDgHZdOlKiS6HSFZjodC15grlpcM3lLw3FiZF5K9-FlsaB9yO5gL5-hGNPnfV"},"time":{"created":1798541663791,"completed":1798541663793}}');
INSERT INTO session_part VALUES('msg_2c16fdb83001eyowILXRaQGet7', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'tool', 'call_01a2c16fdd107104a955300d5e1045c1', 1798541663794, 1798541663826, '{"type":"tool","id":"call_01a2c16fdd107104a955300d5e1045c1","name":"read","executed":false,"native":{"itemId":"fc_01a2c16fdd107104a955300d5e1045c1"},"state":{"status":"completed","input":{"path":"README.md"},"content":[{"type":"text","text":"Read file README.md, lines 1-3\n1: # Demo\n2: \n3: A tiny project."}],"metadata":{"truncated":false}},"time":{"created":1798541663794,"ran":1798541663812,"completed":1798541663826}}');
INSERT INTO session_part VALUES('msg_2c16fdb83001eyowILXRaQGet7', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 2, 'tool', 'call_01a2c16fdd4574b885190b1c1c22bbf3', 1798541663795, 1798541663828, '{"type":"tool","id":"call_01a2c16fdd4574b885190b1c1c22bbf3","name":"read","executed":false,"native":{"itemId":"fc_01a2c16fdd4574b885190b1c1c22bbf3"},"state":{"status":"completed","input":{"path":"note.txt"},"content":[{"type":"text","text":"Read file note.txt, lines 1-2\n1: alpha\n2: gamma"}],"metadata":{"truncated":false}},"time":{"created":1798541663795,"ran":1798541663815,"completed":1798541663828}}');
INSERT INTO session_part VALUES('msg_2c16fdb83001eyowILXRaQGet7', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 3, 'tool', 'call_01a2c16fdd8a70f395599b2b3a1314ff', 1798541663797, 1798541663829, '{"type":"tool","id":"call_01a2c16fdd8a70f395599b2b3a1314ff","name":"read","executed":false,"native":{"itemId":"fc_01a2c16fdd8a70f395599b2b3a1314ff"},"state":{"status":"completed","input":{"path":"calc.py"},"content":[{"type":"text","text":"Read file calc.py, lines 1-2\n1: def add(a, b):\n2:     return a + b"}],"metadata":{"truncated":false}},"time":{"created":1798541663797,"ran":1798541663818,"completed":1798541663829}}');
INSERT INTO session_part VALUES('msg_2c16fde65001uHuBMSpICuhJcg', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541664541, 1798541664543, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b339160fc70fc95da684c2f:rs_01a2c16fdf9f730684169c7fd7dbe3c5","reasoningEncryptedContent":"Q-PaDgG9ulAjp1ZhtpBTCJuNOjuKvESGB33q2a5IhrFfbT3RAJap6KfNBbs5iSzy"},"time":{"created":1798541664541,"completed":1798541664543}}');
INSERT INTO session_part VALUES('msg_2c16fde65001uHuBMSpICuhJcg', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'tool', 'call_01a2c16fdf9f730684169c80f7970529', 1798541664545, 1798541664554, '{"type":"tool","id":"call_01a2c16fdf9f730684169c80f7970529","name":"write","executed":false,"native":{"itemId":"fc_01a2c16fdf9f730684169c80f7970529"},"state":{"status":"completed","input":{"path":"notes.txt","content":"alpha\nbeta\n"},"content":[{"type":"text","text":"Created file successfully: notes.txt"}],"metadata":{"truncated":false}},"time":{"created":1798541664545,"ran":1798541664548,"completed":1798541664554}}');
INSERT INTO session_part VALUES('msg_2c16fe146001NJTzUf37XI35TN', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541665211, 1798541665230, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b339161e6f361b2541245d8:rs_01a2c16fe2ef733bbc637567d94d21e0","reasoningEncryptedContent":"Q-PaDgHP4N_l0yjqmji3OQTlN_JazMbK7l7nkF23rr3eMFE4kSJlpphVEakPXXEr"},"time":{"created":1798541665211,"completed":1798541665230}}');
INSERT INTO session_part VALUES('msg_2c16fe146001NJTzUf37XI35TN', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'tool', 'call_01a2c16fe2f07205b6e85d04d53a37c6', 1798541665231, 1798541665239, '{"type":"tool","id":"call_01a2c16fe2f07205b6e85d04d53a37c6","name":"edit","executed":false,"native":{"itemId":"fc_01a2c16fe2f07205b6e85d04d53a37c6"},"state":{"status":"completed","input":{"path":"notes.txt","oldString":"beta","newString":"gamma"},"content":[{"type":"text","text":"Edited notes.txt (1 replacement)"}],"metadata":{"files":[{"file":"notes.txt","patch":"Index: notes.txt\n===================================================================\n--- notes.txt\n+++ notes.txt\n@@ -1,2 +1,2 @@\n alpha\n-beta\n+gamma\n","status":"modified","additions":1,"deletions":1}],"truncated":false}},"time":{"created":1798541665231,"ran":1798541665235,"completed":1798541665239}}');
INSERT INTO session_part VALUES('msg_2c16fe3fc001HCF9MHF7z4yQSJ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541666445, 1798541666447, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b339162709bf5698288450a:rs_01a2c16fe7087744a43b87c533ddb176","reasoningEncryptedContent":"Q-PaDgEb-GRLMLMRHDic2v18NSiWC8UssHYSGc1i3HK8vVD6wrE3X2QtsotQiPRy"},"time":{"created":1798541666445,"completed":1798541666447}}');
INSERT INTO session_part VALUES('msg_2c16fe3fc001HCF9MHF7z4yQSJ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'tool', 'call_01a2c16fe7087744a43b87c7181dad2f', 1798541666448, 1798541666534, '{"type":"tool","id":"call_01a2c16fe7087744a43b87c7181dad2f","name":"shell","executed":false,"native":{"itemId":"fc_01a2c16fe7087744a43b87c7181dad2f"},"state":{"status":"completed","input":{"command":"echo failing >&2; exit 3"},"content":[{"type":"text","text":"failing\n"},{"type":"text","text":"Exit code: 3"}],"metadata":{"status":"completed","truncated":false,"exit":3}},"time":{"created":1798541666448,"ran":1798541666451,"completed":1798541666534}}');
INSERT INTO session_part VALUES('msg_2c16fe8f6001F5ThyZFx0BwpHQ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541667632, 1798541667633, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b339162aa78d172dfa44353:rs_01a2c16fea3077989b08c7feccc4781c","reasoningEncryptedContent":"Q-PaDgFn9NzCm5NrCzKmWe3yV3Drqr9GImX4VTm4RX48O9UXKq-bEbsXok659Voy"},"time":{"created":1798541667632,"completed":1798541667633}}');
INSERT INTO session_part VALUES('msg_2c16fe8f6001F5ThyZFx0BwpHQ', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'tool', 'call_01a2c16fea3077989b08c7ffa72c7472', 1798541667635, 1798541667651, '{"type":"tool","id":"call_01a2c16fea3077989b08c7ffa72c7472","name":"subagent","executed":false,"native":{"itemId":"fc_01a2c16fea3077989b08c7ffa72c7472"},"state":{"status":"completed","input":{"agent":"general","description":"Summarize calc.py","prompt":"Read calc.py in /work/opencode/suite/proj and summarize what it does in one or two sentences. Return only the summary."},"content":[{"type":"text","text":"The subagent is working in the background (sessionID: ses_d3e9012c4ffeT6er3AzUrzyVv2). You will receive a <background-result kind=\"subagent\"> message when it goes idle, and again after each later round of work.\nDO NOT sleep, poll, proactively check on its progress, or duplicate this subagent''s work.\nWork on non-overlapping tasks, or briefly tell the user what you launched and end your response.\nTo send it follow-ups or change its instructions while it runs, call subagent again with this sessionID."}],"metadata":{"sessionID":"ses_d3e9012c4ffeT6er3AzUrzyVv2","status":"running","truncated":false}},"time":{"created":1798541667635,"ran":1798541667638,"completed":1798541667651}}');
INSERT INTO session_part VALUES('msg_2c16fed52001hJWPtZj9PxROJg', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 0, 'reasoning', NULL, 1798541668241, 1798541668242, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b3391649f25b61e9be7422d:rs_01a2c16feead7195b037e4bc58025828","reasoningEncryptedContent":"Q-PaDgHXNfNgAp0nr-8vtOx_n1MVCpCvG9bnVLXyd4v42A1JpuYZe2KttcMO5k1W"},"time":{"created":1798541668241,"completed":1798541668242}}');
INSERT INTO session_part VALUES('msg_2c16fed52001hJWPtZj9PxROJg', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 1, 'text', NULL, 1798541668253, 1798541668255, '{"type":"text","text":"Reading `calc.py` to summarize it — returning only the summary.","native":{"itemId":"rs_01a2c16fef0e710b8e43eb8df5a0a86d","phase":"commentary"}}');
INSERT INTO session_part VALUES('msg_2c16fed52001hJWPtZj9PxROJg', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 2, 'tool', 'call_01a2c16fef2874778765e2d08c348e3e', 1798541668256, 1798541668338, '{"type":"tool","id":"call_01a2c16fef2874778765e2d08c348e3e","name":"read","executed":false,"native":{"itemId":"fc_01a2c16fef2874778765e2d08c348e3e"},"state":{"status":"completed","input":{"path":"/work/opencode/suite/proj/calc.py"},"content":[{"type":"text","text":"Read file /work/opencode/suite/proj/calc.py, lines 1-2\n1: def add(a, b):\n2:     return a + b"}],"metadata":{"truncated":false}},"time":{"created":1798541668256,"ran":1798541668335,"completed":1798541668338}}');
INSERT INTO session_part VALUES('msg_2c16fed65001isg6mHIntk3q7F', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541668814, 1798541668815, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b33916440b3a1404a9b435b:rs_01a2c16fee9f77f98bd8e5f8294ca3c4","reasoningEncryptedContent":"Q-PaDgE5ugVaoTbq41RLQdvOFDpgJhkm_672LqfdNjJx_yCr5LVL1bMHlw8rDKy5"},"time":{"created":1798541668814,"completed":1798541668815}}');
INSERT INTO session_part VALUES('msg_2c16fed65001isg6mHIntk3q7F', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'text', NULL, 1798541668816, 1798541668819, '{"type":"text","text":"Work is done: read `README.md`, created `notes.txt` with alpha/beta and edited beta→gamma, ran the failing shell command (exit 3), and started a subagent to summarize `calc.py`.","native":{"itemId":"msg_01a2c16ff0ec73df8b30ff373e089195"}}');
INSERT INTO session_part VALUES('msg_2c16ff003001UevI98s1F2bNTK', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 0, 'reasoning', NULL, 1798541669245, 1798541669246, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b3391644a30304d457b488b:rs_01a2c16ff1b572f78029bd8fc73f52c5","reasoningEncryptedContent":"Q-PaDgG3ZKisotKsFwwXJVz-LYTeeyP3WD1_xkIjxWrb7nWrtrVWb_CAbi5PtRUv"},"time":{"created":1798541669245,"completed":1798541669246}}');
INSERT INTO session_part VALUES('msg_2c16ff003001UevI98s1F2bNTK', 'ses_d3e9012c4ffeT6er3AzUrzyVv2', 1, 'text', NULL, 1798541669247, 1798541669249, '{"type":"text","text":"It defines an `add` function that returns the sum of its two arguments.","native":{"itemId":"msg_01a2c16ff1b67340be074d6d276e1ecc"}}');
INSERT INTO session_part VALUES('msg_2c16ff39e0014bAmH8z4SP3wJX', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 0, 'reasoning', NULL, 1798541670079, 1798541670080, '{"type":"reasoning","text":"","native":{"itemId":"rs_6b3391651bee86a657fe45da:rs_01a2c16ff5e776aba491b2a2b0f77750","reasoningEncryptedContent":"Q-PaDgHFIKsZ5NSOit6gQsqLIIARmkBp4hw6TCDLnr74NysVnkksywuzd1FnFFBv"},"time":{"created":1798541670079,"completed":1798541670080}}');
INSERT INTO session_part VALUES('msg_2c16ff39e0014bAmH8z4SP3wJX', 'ses_d3e902d57ffeT7WrPR5XnpmAo7', 1, 'text', NULL, 1798541670127, 1798541670137, '{"type":"text","text":"Subagent summary of `calc.py`: it defines an `add` function that returns the sum of its two arguments.","native":{"itemId":"msg_01a2c16ff67877a186fa1d698413adae"}}');
CREATE TABLE `blob` (
          `hash` text PRIMARY KEY,
          `mime` text NOT NULL,
          `bytes` integer NOT NULL,
          `width` integer,
          `height` integer,
          `data` blob NOT NULL,
          `time_created` integer NOT NULL
        );
CREATE TABLE `kv` (
          `key` text PRIMARY KEY,
          `value` text NOT NULL,
          `time_created` integer NOT NULL,
          `time_updated` integer NOT NULL
        );
INSERT INTO kv VALUES('project.icon.discovery_version', '2', 1798541660722, 1798541660722);
