#!/usr/bin/env python3
"""High-signal BIRD train exemplars distilled from v2.7 failure experience.

The examples come from different databases in the public BIRD train split, not
from the 11 dev databases used by the 30-question evaluation. They teach
transferable conventions rather than current-test answers:

1. Evidence-explicit field binding beats a natural-sounding SQL synonym;
2. count the requested entity with DISTINCT when a join multiplies rows;
3. percentage denominator is the target observation population;
4. requested full names are projected as their separate stored columns;
5. a superlative returns only the requested attribute via ORDER BY + LIMIT 1.
"""

FEWSHOT_MESSAGE = r"""Reference patterns distilled from other BIRD databases (train split).
Use these as transferable problem-solving experience, not as table-name or
answer templates. Every new question still follows its own Evidence, schema
and actual database observations.

=== Pattern 1: Evidence binds a phrase to a stored field; do not substitute a natural-language guess ===
Database excerpt: twitter(TweetID, UserID, text, Reach)
Question: How many unique users have seen tweet with text `Happy New Year to all those AWS instances of ours!`?
Evidence: "Happy New Year to all those AWS instances of ours!" is the text; seen unique users refers to Reach.
Reference trajectory:
  {"action":"query","sql":"SELECT COUNT(*) AS n, MIN(Reach) AS mn, MAX(Reach) AS mx FROM twitter WHERE text = 'Happy New Year to all those AWS instances of ours!'","reason":"Evidence maps seen unique users to the stored field Reach; verify how many rows match the text and the recorded Reach values."}
  Observation (real DB): [{"n":1,"mn":2087,"mx":2087}]
  {"action":"candidate","sql":"SELECT Reach FROM twitter WHERE text = 'Happy New Year to all those AWS instances of ours!'","reason":"The Evidence explicitly binds the requested unique-user count to the precomputed Reach field; there is one matching tweet and its Reach is 2087."}
  Observation (real DB): one row, one column Reach = 2087.
  {"action":"validate","validation":{"checks":[{"aspect":"output columns/cardinality","status":"pass","observed":"one scalar column Reach"},{"aspect":"grain/joins/filters","status":"pass","observed":"exact tweet text filter returns one stored row"},{"aspect":"aggregation/time/ties","status":"pass","observed":"Evidence asks for stored Reach, not COUNT(DISTINCT UserID)"}],"needs_revision":false},"reason":"The actual result matches the Evidence-bound field and requested scalar."}
  {"action":"finish","reason":"The executed candidate returns the evidential Reach value for the unique matching tweet."}
Lesson: ordinary wording like "unique users" can tempt COUNT(DISTINCT UserID), but an explicit Evidence binding to Reach overrides that guess.

=== Pattern 2: counting an entity after a one-to-many join requires the right DISTINCT scope ===
Question: Among the publishers in the USA, how many of them have published books that are over $15?
Evidence: are over $15 refers to price > 15
Schema excerpt: publishers(pub_id, country); titles(title_id, pub_id, price)
SQL: SELECT COUNT(DISTINCT T1.pub_id) FROM titles AS T1 INNER JOIN publishers AS T2 ON T1.pub_id = T2.pub_id WHERE T2.country = 'USA' AND T1.price > 15
Lesson: the question asks "how many publishers", while one publisher may have many qualifying titles. Counting joined title rows overcounts; COUNT(DISTINCT publisher key) follows the requested entity grain.

=== Pattern 3: percentage denominator is the qualifying observation population ===
Question: What's the percentage of the users who have rated "1" on the movie "When Will I Be Loved"?
Evidence: When Will I Be Loved is movie_title; rated 1 refers to rating_score = 1; percentage = Divide(Count(rating_id where rating_score = 1), Count(rating_id)) * 100
Schema excerpt: movies(movie_id, movie_title); ratings(rating_id, movie_id, rating_score)
SQL: SELECT CAST(SUM(CASE WHEN T1.rating_score = 1 THEN 1 ELSE 0 END) AS REAL) * 100 / COUNT(*) FROM ratings AS T1 INNER JOIN movies AS T2 ON T1.movie_id = T2.movie_id WHERE T2.movie_title = 'When Will I Be Loved'
Lesson: apply the entity/title filter first; numerator and denominator then count the same target rating rows. Use REAL division and *100 for a percentage, and do not deduplicate unless the requested unit requires it.

=== Pattern 4: separately requested stored fields are output as separate columns ===
Question: Please list the full names of all the male clients in the Pacific division.
Evidence: full names = first, middle, last; male refers to sex = 'Male';
Schema excerpt: client(client_id, first, middle, last, sex, district_id); district(district_id, division)
SQL: SELECT T1.first, T1.middle, T1.last FROM client AS T1 INNER JOIN district AS T2 ON T1.district_id = T2.district_id WHERE T2.division = 'Pacific' AND T1.sex = 'Male'
Lesson: when Evidence decomposes "full name" into stored first/middle/last fields, keep those requested fields separate. Do not concatenate into one invented display string or add an unrequested ID column.

=== Pattern 5: superlative joins to the fact carrying the measure, returns only the requested attribute ===
Question: What is the name of the movie whose critic received the highest number of likes related to the critic made by the user rating the movie?
Evidence: number of likes received refers to critic_likes; received the highest number of likes refers to MAX(critic_likes);
Schema excerpt: movies(movie_id, movie_title); ratings(movie_id, critic_likes)
SQL: SELECT T2.movie_title FROM ratings AS T1 INNER JOIN movies AS T2 ON T1.movie_id = T2.movie_id ORDER BY T1.critic_likes DESC LIMIT 1
Lesson: rank on the fact column that actually carries the evidenced measure, then return only the attribute requested (movie_title). Do not add the measure as an extra output column unless requested.

Across all patterns: understand the requested entity/output/grain first; use Evidence-explicit field bindings; use compact database probes to verify real facts when uncertain; after execution compare actual columns/rows with the original question; revise concrete mismatches and validate the final candidate."""
