"""The vector store (az_core.vector_store) against a real Postgres with
pgvector (2026-12-01).

Every method, filter and return shape the backends use, checked on a live
database rather than a stand-in, because the point of the module is to behave
as the store it replaced did (chromadb 0.5.23): metadata that MERGES on
upsert and update, an add that skips a stored id, rows in write order,
embeddings as a 2-D numpy array, cosine distance with a zero vector at 1.0,
and chromadb's refusals. And what is new: the search is exact (a brute-force
numpy reference agrees with the SQL's order), no approximate index exists,
names and filter keys are checked before any SQL, and a value shaped like SQL
is only ever data.

Where the database comes from: AZ_TEST_VECTOR_DATABASE_URL (and
AZ_TEST_VECTOR_DB_PASSWORD when the URL carries none). CI starts one as a
service container from the image docker-compose.yml pins and sets
AZ_TEST_REQUIRE_VECTOR_DB=1, so a missing database FAILS there instead of
skipping; on a workstation without one these skip, and say so. A throwaway
one, the same image:

  docker run -d --rm --name az-pgvector-test -p 127.0.0.1:55432:5432 \\
    -e POSTGRES_PASSWORD=<any> pgvector/pgvector:<the compose file's tag@digest>
  AZ_TEST_VECTOR_DATABASE_URL=postgresql://postgres@127.0.0.1:55432/postgres \\
    AZ_TEST_VECTOR_DB_PASSWORD=<the same> python -m pytest packages/az-core/tests

The tables are emptied before and after each test: point this at a database
that holds nothing you want.
"""

import io
import os
import re
import threading

import pytest

np = pytest.importorskip("numpy")
psycopg = pytest.importorskip("psycopg")

from az_core import vector_store as vs  # noqa: E402

DSN = os.getenv("AZ_TEST_VECTOR_DATABASE_URL", "")
PASSWORD = os.getenv("AZ_TEST_VECTOR_DB_PASSWORD") or None

if not DSN:
    if os.getenv("AZ_TEST_REQUIRE_VECTOR_DB") == "1":
        raise RuntimeError("AZ_TEST_REQUIRE_VECTOR_DB=1 and no AZ_TEST_VECTOR_DATABASE_URL: "
                           "the vector store's tests must run here, not skip")
    pytest.skip("no AZ_TEST_VECTOR_DATABASE_URL: the vector store's tests need a "
                "Postgres with pgvector (see this file's docstring)", allow_module_level=True)


def _wipe(client):
    with client._cursor() as cur:
        cur.execute("TRUNCATE az_vector_records, az_vector_collections")


@pytest.fixture
def client():
    c = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=4)
    c.list_collections()          # the tables exist from here
    _wipe(c)
    yield c
    _wipe(c)
    c.close()


@pytest.fixture
def col(client):
    return client.get_or_create_collection("knowledge_base")


def _seed(col):
    col.add(ids=["b", "a", "c"],
            embeddings=[[1.0, 0.0, 0.0], [0.0, 1.0, 0.0], [1.0, 1.0, 0.0]],
            documents=["B", "A", "C"],
            metadatas=[{"source": "s1", "n": 1}, {"source": "s2", "f": 1.5, "t": True},
                       {"source": "s1"}])


# -- names -------------------------------------------------------------------

TAKEN = ["abc", "kb_sales", "kb_hr-2", "a.b", "x" * 63, "knowledge_base", "kb_help", "9ab"]
REFUSED = ["ab", "x" * 64, "-ab", "ab-", "_ab", "ab_", "a..b", "192.168.0.1", "a b",
           "kb_x;drop", "kb_x'", 'kb_"x"', "kb_x\x00", "", None, 5]


@pytest.mark.parametrize("name", TAKEN)
def test_a_name_inside_the_rule_is_taken(name):
    vs.check_collection_name(name)


@pytest.mark.parametrize("name", REFUSED)
def test_a_name_outside_the_rule_is_refused_and_not_quoted(name):
    with pytest.raises(ValueError) as e:
        vs.check_collection_name(name)
    if isinstance(name, str) and len(name) > 3:
        assert name not in str(e.value)


def test_every_client_door_checks_the_name_before_any_sql(client):
    bad = "kb_x; DROP TABLE az_vector_records"
    for call in (client.get_collection, client.get_or_create_collection,
                 client.create_collection, client.delete_collection):
        with pytest.raises(ValueError):
            call(bad)
    with client._cursor() as cur:
        cur.execute("SELECT to_regclass('az_vector_records') IS NOT NULL")
        assert cur.fetchone()[0] is True


# -- collections -------------------------------------------------------------


def test_get_or_create_makes_one_and_keeps_its_metadata(client):
    first = client.get_or_create_collection("kb_sales", metadata={"made": "first"})
    again = client.get_or_create_collection("kb_sales", metadata={"made": "second"})
    assert first.id == again.id and again.metadata == {"made": "first"}
    assert [c.name for c in client.list_collections()] == ["kb_sales"]
    assert repr(again) == "Collection(name=kb_sales)"


def test_create_on_an_existing_name_and_get_or_delete_of_a_missing_one_refuse(client):
    client.create_collection("kb_sales")
    with pytest.raises(vs.UniqueConstraintError):
        client.create_collection("kb_sales")
    with pytest.raises(vs.InvalidCollectionError):
        client.get_collection("kb_gone")
    with pytest.raises(ValueError):          # chromadb raised a ValueError here
        client.delete_collection("kb_gone")


def test_delete_collection_takes_its_rows_and_a_new_one_has_a_new_id(client, col):
    _seed(col)
    old_id = col.id
    client.delete_collection("knowledge_base")
    with client._cursor() as cur:
        cur.execute("SELECT count(*) FROM az_vector_records")
        assert cur.fetchone()[0] == 0
    fresh = client.get_or_create_collection("knowledge_base")
    assert fresh.id != old_id and fresh.count() == 0


def test_a_handle_to_a_deleted_collection_raises_on_read_and_write(client, col):
    _seed(col)
    client.delete_collection("knowledge_base")
    client.get_or_create_collection("knowledge_base")
    for call in (lambda: col.count(), lambda: col.get(),
                 lambda: col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=1),
                 lambda: col.upsert(ids=["x"], embeddings=[[1.0, 0.0, 0.0]], documents=["X"],
                                    metadatas=[{"source": "x"}]),
                 lambda: col.delete(ids=["b"])):
        with pytest.raises(vs.InvalidCollectionError):
            call()


# -- get ---------------------------------------------------------------------


def test_get_returns_chromadbs_shape_in_write_order(col):
    _seed(col)
    got = col.get()
    assert got["ids"] == ["b", "a", "c"]
    assert got["documents"] == ["B", "A", "C"]
    assert got["metadatas"] == [{"source": "s1", "n": 1},
                                {"source": "s2", "f": 1.5, "t": True}, {"source": "s1"}]
    assert got["embeddings"] is None
    assert set(got) >= {"ids", "embeddings", "documents", "metadatas", "uris", "data", "included"}
    # Asked out of order, answered in write order - as chromadb did.
    assert col.get(ids=["c", "b"], include=[])["ids"] == ["b", "c"]
    only_ids = col.get(ids=["c"], include=[])
    assert only_ids["documents"] is None and only_ids["metadatas"] is None


def test_get_returns_embeddings_as_a_2d_numpy_array(col):
    _seed(col)
    embs = col.get(include=["embeddings"])["embeddings"]
    assert isinstance(embs, np.ndarray) and embs.shape == (3, 3) and embs.dtype == np.float64
    assert embs[1].tolist() == [0.0, 1.0, 0.0]
    with pytest.raises(ValueError):
        bool(embs)             # the truth test the backends' `is not None` guards avoid
    empty = col.get(ids=["missing"], include=["embeddings"])["embeddings"]
    assert isinstance(empty, np.ndarray) and len(empty) == 0


def test_get_pages_with_limit_and_offset(col):
    _seed(col)
    assert col.get(limit=2, offset=1, include=[])["ids"] == ["a", "c"]
    assert col.get(limit=1, include=[])["ids"] == ["b"]
    assert col.get(offset=3, include=[])["ids"] == []


def test_get_refuses_what_chromadb_refused(col):
    with pytest.raises(ValueError):
        col.get(ids=[])
    with pytest.raises(vs.DuplicateIDError):
        col.get(ids=["a", "a"])
    with pytest.raises(ValueError):
        col.get(include=["distances"])
    with pytest.raises(ValueError):
        col.get(limit=-1)


# -- writes ------------------------------------------------------------------


def test_upsert_replaces_text_and_vector_and_merges_metadata_in_place(col):
    _seed(col)
    col.upsert(ids=["a"], embeddings=[[0.0, 0.0, 1.0]], documents=["A2"],
               metadatas=[{"source": "s3"}])
    got = col.get(ids=["a"], include=["documents", "metadatas", "embeddings"])
    assert got["documents"] == ["A2"]
    assert got["metadatas"] == [{"source": "s3", "f": 1.5, "t": True}]   # merged
    assert got["embeddings"][0].tolist() == [0.0, 0.0, 1.0]
    assert col.get(include=[])["ids"] == ["b", "a", "c"]                    # same place
    col.upsert(ids=["d"], embeddings=[[0.0, 0.0, 1.0]], documents=["D"],
               metadatas=[{"source": "s4"}])
    assert col.get(include=[])["ids"] == ["b", "a", "c", "d"]


def test_upsert_with_no_metadata_keeps_the_rows_and_none_then_a_dict_replaces_it(col):
    col.upsert(ids=["e"], embeddings=[[0.0, 0.0, 1.0]], documents=["E"], metadatas=[None])
    assert col.get(ids=["e"])["metadatas"] == [None]
    col.upsert(ids=["e"], embeddings=[[0.0, 0.0, 1.0]], documents=["E2"],
               metadatas=[{"k": "v"}])
    assert col.get(ids=["e"])["metadatas"] == [{"k": "v"}]
    col.upsert(ids=["e"], embeddings=[[0.0, 1.0, 0.0]], documents=["E3"])
    assert col.get(ids=["e"])["metadatas"] == [{"k": "v"}]


def test_add_skips_an_id_already_stored(col):
    _seed(col)
    col.add(ids=["a"], embeddings=[[1.0, 0.0, 0.0]], documents=["A3"],
            metadatas=[{"source": "s4"}])
    got = col.get(ids=["a"], include=["documents", "metadatas", "embeddings"])
    assert got["documents"] == ["A"]
    assert got["metadatas"] == [{"source": "s2", "f": 1.5, "t": True}]
    assert got["embeddings"][0].tolist() == [0.0, 1.0, 0.0]


def test_update_merges_metadata_and_skips_an_id_not_stored(col):
    _seed(col)
    col.update(ids=["a", "missing"], metadatas=[{"x": "y"}, {"x": "z"}])
    assert col.get(ids=["a", "missing"])["metadatas"] == [
        {"source": "s2", "f": 1.5, "t": True, "x": "y"}]
    assert col.count() == 3
    with pytest.raises(ValueError):
        col.update(ids=["a"], metadatas=[{"x": None}])      # a None value: refused
    with pytest.raises(ValueError):
        col.update(ids=["a"], metadatas=[{}])               # an empty dict: refused
    col.update(ids=["b"], embeddings=[[0.0, 0.0, 2.0]])
    assert col.get(ids=["b"], include=["embeddings", "metadatas"])["metadatas"] == [
        {"source": "s1", "n": 1}]
    with pytest.raises(vs.InvalidDimensionError):
        col.update(ids=["b"], embeddings=[[0.0, 1.0]])


def test_delete_by_ids_by_where_and_by_both(col):
    _seed(col)
    col.delete(ids=["nope"])                                # not stored: no error
    col.delete(ids=["a"])
    assert col.get(include=[])["ids"] == ["b", "c"]
    col.delete(ids=["b", "c"], where={"n": 1})
    assert col.get(include=[])["ids"] == ["c"]
    col.delete(where={"source": "s1"})
    assert col.count() == 0
    with pytest.raises(ValueError):
        col.delete()                     # never "everything" by omission
    with pytest.raises(ValueError):
        col.delete(ids=[])


def test_writes_refuse_what_chromadb_refused(col):
    one = dict(embeddings=[[1.0, 0.0, 0.0]], documents=["X"], metadatas=[{"s": "x"}])
    with pytest.raises(vs.DuplicateIDError):
        col.upsert(ids=["g", "g"], embeddings=[[1.0, 0.0, 0.0]] * 2, documents=["G"] * 2,
                   metadatas=[{"k": "v"}] * 2)
    with pytest.raises(ValueError):
        col.upsert(ids=[], embeddings=[], documents=[], metadatas=[])
    with pytest.raises(ValueError):
        col.upsert(ids=["x"], embeddings=[[1.0, 0.0, 0.0]], documents=["X"], metadatas=[{}])
    for bad in ({"k": None}, {"k": [1]}, {"k": {"a": 1}}, {"k": float("nan")}, {1: "v"},
                {"k": "a\x00b"}):
        with pytest.raises(ValueError):
            col.upsert(ids=["x"], embeddings=[[1.0, 0.0, 0.0]], documents=["X"],
                       metadatas=[bad])
    with pytest.raises(ValueError):
        col.upsert(ids=["x"], embeddings=[[float("nan"), 0.0, 0.0]], documents=["X"],
                   metadatas=[{"s": "x"}])
    with pytest.raises(ValueError):
        col.upsert(ids=["x"], embeddings=[[1.0, 0.0, 0.0]], documents=["a\x00b"],
                   metadatas=[{"s": "x"}])
    with pytest.raises(ValueError):
        col.upsert(ids=["x" * (vs.MAX_ID_LENGTH + 1)], **one)
    with pytest.raises(ValueError):
        col.upsert(ids=["x", "y"], **one)                    # lengths disagree
    with pytest.raises(ValueError):
        col.upsert(ids=["x"], documents=["X"], metadatas=[{"s": "x"}])   # no vector
    assert col.count() == 0


def test_the_first_write_sets_the_width_and_another_is_refused(col):
    col.upsert(ids=["x"], embeddings=[[1.0, 0.0, 0.0]], documents=["X"], metadatas=[{"s": "x"}])
    with pytest.raises(vs.InvalidDimensionError):
        col.upsert(ids=["y"], embeddings=[[1.0, 0.0, 0.0, 0.0]], documents=["Y"],
                   metadatas=[{"s": "y"}])
    with pytest.raises(vs.InvalidDimensionError):
        col.query(query_embeddings=[[1.0, 0.0]], n_results=1)
    with pytest.raises(vs.InvalidDimensionError):
        col.add(ids=["z", "w"], embeddings=[[1.0, 0.0, 0.0], [1.0, 0.0]], documents=["Z", "W"],
                metadatas=[{"s": "z"}, {"s": "w"}])
    assert col.count() == 1


def test_numpy_vectors_are_taken_as_lists(col):
    col.upsert(ids=["x"], embeddings=np.array([[0.5, 0.25, 0.0]]), documents=["X"],
               metadatas=[{"s": "x"}])
    assert col.get(include=["embeddings"])["embeddings"][0].tolist() == [0.5, 0.25, 0.0]


# -- where -------------------------------------------------------------------


def test_the_filters_the_backends_send(col):
    _seed(col)

    def ids(where):
        return col.get(where=where, include=[])["ids"]

    assert ids({"source": "s1"}) == ["b", "c"]
    assert ids({"$and": [{"source": "s1"}, {"n": 1}]}) == ["b"]
    assert ids({"$or": [{"source": "s2"}, {"n": 1}]}) == ["b", "a"]
    assert ids({"$or": [{"$and": [{"source": "s1"}, {"n": 1}]}, {"t": True}]}) == ["b", "a"]
    assert ids({"source": {"$eq": "s2"}}) == ["a"]
    assert ids({"t": True}) == ["a"]
    assert ids({"n": 1.0}) == ["b"]            # 1 and 1.0 are equal, as in chromadb
    assert ids({"t": "true"}) == []            # a string is not a bool
    assert ids({"absent": "x"}) == []


@pytest.mark.parametrize("where", [
    {"source": "s1", "n": 1},                    # two keys: chromadb refused it too
    {"$or": [{"source": "s1"}]},                 # $or of one
    {"$and": "source"},
    {"source": {"$ne": "s1"}},                   # not an operator this store sends
    {"source": {"$in": ["s1"]}},
    {"$not": {"source": "s1"}},
    {"source": ["s1"]},
    {"source": None},
])
def test_a_filter_outside_what_is_supported_is_refused(col, where):
    _seed(col)
    with pytest.raises(ValueError):
        col.get(where=where)


@pytest.mark.parametrize("key", [
    "source') OR 1=1 --", "source\" = 'x", "$where", "a b", "1abc", "x" * 65, "a;b",
    "metadata->>'source'", "",
])
def test_an_injection_through_a_filter_key_is_refused_before_any_sql(col, key):
    _seed(col)
    with pytest.raises(ValueError):
        col.get(where={key: "s1"})
    with pytest.raises(ValueError):
        col.delete(where={key: "s1"})
    assert col.count() == 3


def test_a_filter_value_or_an_id_shaped_like_sql_is_only_data(client, col):
    _seed(col)
    for value in ("s1' OR '1'='1", "s1'); DROP TABLE az_vector_records; --", "%s", "%(x)s"):
        assert col.get(where={"source": value}, include=[])["ids"] == []
        col.delete(where={"source": value})
    odd = "x'); DROP TABLE az_vector_records; --"
    col.upsert(ids=[odd], embeddings=[[0.0, 0.0, 1.0]], documents=[odd + " %s"],
               metadatas=[{"source": odd, "q": "%(c)s"}])
    got = col.get(ids=[odd])
    assert got["ids"] == [odd] and got["documents"] == [odd + " %s"]
    assert got["metadatas"] == [{"source": odd, "q": "%(c)s"}]
    assert col.get(where={"source": odd}, include=[])["ids"] == [odd]
    assert col.count() == 4
    assert [c.name for c in client.list_collections()] == ["knowledge_base"]


# -- query -------------------------------------------------------------------


def test_query_returns_chromadbs_shape(col):
    _seed(col)
    q = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=2)
    assert q["ids"] == [["b", "c"]]
    assert q["documents"] == [["B", "C"]]
    assert q["metadatas"] == [[{"source": "s1", "n": 1}, {"source": "s1"}]]
    assert q["distances"][0][0] == pytest.approx(0.0, abs=1e-7)
    assert q["distances"][0][1] == pytest.approx(1 - 1 / np.sqrt(2), abs=1e-6)
    assert q["embeddings"] is None
    only = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=2, include=["distances"])
    assert only["documents"] is None and only["metadatas"] is None and len(only["distances"][0]) == 2
    with_emb = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=1,
                         include=["embeddings"])
    assert isinstance(with_emb["embeddings"][0], np.ndarray)
    assert with_emb["embeddings"][0].shape == (1, 3)


def test_n_results_past_the_rows_returns_every_row_and_below_one_is_refused(col):
    _seed(col)
    q = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=10, include=["distances"])
    assert q["ids"] == [["b", "c", "a"]]
    assert q["distances"][0][2] == pytest.approx(1.0, abs=1e-7)
    for bad in (0, -1, True, 2.5):
        with pytest.raises(ValueError):
            col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=bad)


def test_an_empty_collection_answers_empty_lists(col):
    q = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=3)
    assert q["ids"] == [[]] and q["documents"] == [[]] and q["distances"] == [[]]
    assert col.get(include=["embeddings", "documents", "metadatas"])["ids"] == []


def test_a_zero_vector_is_at_distance_one_as_chromadb_answered(col):
    col.add(ids=["b", "z"], embeddings=[[1.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
            documents=["B", "Z"], metadatas=[{"s": "b"}, {"s": "z"}])
    q = col.query(query_embeddings=[[0.0, 0.0, 0.0]], n_results=2, include=["distances"])
    assert q["distances"] == [[1.0, 1.0]]
    q = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=2, include=["distances"])
    assert q["ids"] == [["b", "z"]]
    assert q["distances"][0][0] == pytest.approx(0.0, abs=1e-7) and q["distances"][0][1] == 1.0


def test_the_distance_is_one_minus_cosine_so_one_minus_half_of_it_is_a_score(col):
    """The backends score a candidate 1 - d/2 (database._hybrid_rank): it
    holds that meaning only if d is 1 - cosine, in [0, 2]."""
    rng = np.random.default_rng(7)
    vecs = rng.standard_normal((40, 16)).astype(np.float32)
    col.add(ids=[f"r{i}" for i in range(40)], embeddings=vecs.tolist(),
            documents=[f"d{i}" for i in range(40)], metadatas=[{"i": i} for i in range(40)])
    q = rng.standard_normal(16).astype(np.float32)
    res = col.query(query_embeddings=[q.tolist()], n_results=40, include=["distances"])
    got = dict(zip(res["ids"][0], res["distances"][0]))
    v64, q64 = vecs.astype(np.float64), q.astype(np.float64)
    want = 1 - (v64 @ q64) / (np.linalg.norm(v64, axis=1) * np.linalg.norm(q64))
    for i in range(40):
        assert got[f"r{i}"] == pytest.approx(want[i], abs=1e-6)
        assert 0.0 <= 1 - got[f"r{i}"] / 2 <= 1.0
    assert min(got.values()) < 1 < max(got.values())       # both sides of orthogonal


def test_the_search_is_exact_the_sql_order_is_the_brute_force_order(col):
    """Exactness: on random 768-wide vectors (the embedder's width), every
    query's top 10 by the SQL is the top 10 by a brute-force numpy cosine,
    in the same order. An approximate index would miss some."""
    rng = np.random.default_rng(20261201)
    n, dim = 600, 768
    vecs = rng.standard_normal((n, dim)).astype(np.float32)
    ids = [f"v{i:04d}" for i in range(n)]
    for start in range(0, n, 200):
        col.add(ids=ids[start:start + 200], embeddings=vecs[start:start + 200].tolist(),
                documents=ids[start:start + 200],
                metadatas=[{"i": i} for i in range(start, min(start + 200, n))])
    v64 = vecs.astype(np.float64)
    norms = np.linalg.norm(v64, axis=1)
    for _ in range(25):
        q = rng.standard_normal(dim).astype(np.float32)
        q64 = q.astype(np.float64)
        dist = 1 - (v64 @ q64) / (norms * np.linalg.norm(q64))
        want = [ids[i] for i in np.argsort(dist, kind="stable")[:10]]
        res = col.query(query_embeddings=[q.tolist()], n_results=10, include=["distances"])
        assert res["ids"][0] == want
        assert res["distances"][0] == pytest.approx(sorted(dist)[:10], abs=1e-6)


def test_no_approximate_index_exists_on_the_vectors(client, col):
    _seed(col)
    with client._cursor() as cur:
        cur.execute("SELECT indexdef FROM pg_indexes WHERE tablename = 'az_vector_records'")
        defs = [r[0] for r in cur.fetchall()]
    assert defs and all(not re.search(r"\b(hnsw|ivfflat)\b", d, re.I) for d in defs), defs
    assert all("embedding" not in d for d in defs), defs


def test_query_with_a_where_searches_only_the_rows_it_names(col):
    _seed(col)
    q = col.query(query_embeddings=[[1.0, 0.0, 0.0]], n_results=3, where={"source": "s2"})
    assert q["ids"] == [["a"]]


# -- the client --------------------------------------------------------------


def test_summary_counts_rows_and_widths(client, col):
    _seed(col)
    client.get_or_create_collection("kb_empty")
    assert client.summary() == {"kb_empty": {"records": 0, "dimension": None, "embedder": None},
                                "knowledge_base": {"records": 3, "dimension": 3,
                                                   "embedder": None}}


def test_describe_never_carries_a_password():
    c = vs.PgVectorClient("postgresql://az_app:hunter2-secret@db.example:5432/az_vectors",
                          password="another-secret")
    said = c.describe()
    assert said == {"host": "db.example", "port": "5432", "dbname": "az_vectors",
                    "user": "az_app"}
    assert "secret" not in repr(said)


def test_building_a_client_connects_nothing():
    c = vs.PgVectorClient("postgresql://nobody@127.0.0.1:1/none", connect_timeout=1)
    assert c._idle == []
    with pytest.raises(vs.VectorStoreError) as e:
        c.list_collections()
    assert "could not be reached" in str(e.value)


@pytest.mark.parametrize("dsn, password", [
    # libpq quotes the token it cannot parse: here, the password itself.
    ("postgresql://az_app:hunter2%zzsecret@127.0.0.1:1/db", None),
    ("postgresql://az_app:hunter2secret@127.0.0.1:1/db", None),
    ("postgresql://az_app@127.0.0.1:1/db?password=hunter2%zzsecret", None),
    ("host=127.0.0.1 port=1 user=az_app password=hunter2secret dbname", None),
    ("postgresql://az_app@127.0.0.1:1/db", "hunter2secret"),
])
def test_a_connection_failure_never_carries_a_password(dsn, password):
    """The failure is raised with the driver's reason and without the
    password or the original exception chained (a traceback would print
    it), whatever form the password came in."""
    import traceback
    c = vs.PgVectorClient(dsn, password=password, connect_timeout=1)
    with pytest.raises(vs.VectorStoreError) as e:
        c.list_collections()
    told = "".join(traceback.format_exception(e.value))
    assert "hunter2" not in told, told
    assert e.value.__cause__ is None and e.value.__context__ is None


def test_the_redaction_keeps_the_user_name():
    """What an operator checks first when a sign-in fails is the user it was
    for: only the password is taken out."""
    c = vs.PgVectorClient("postgresql://az_app:pw-in-url@db:5432/x?password=pw-in-query",
                          password="pw-arg")
    said = c._redact('FATAL: password authentication failed for user "az_app" '
                     "(pw-in-url pw-in-query pw-arg)")
    assert '"az_app"' in said
    assert "pw-in" not in said and "pw-arg" not in said


def test_a_connection_that_died_in_the_pool_is_not_handed_out(client, col):
    _seed(col)
    for conn, _ in list(client._idle):
        conn.close()
    assert col.count() == 3


def test_a_refused_call_leaves_its_connection_usable(client, col):
    _seed(col)
    with pytest.raises(vs.InvalidDimensionError):
        col.query(query_embeddings=[[1.0, 0.0]], n_results=1)
    assert col.count() == 3 and len(client._idle) >= 1


def test_writers_on_many_threads_through_a_small_pool_all_land(col):
    small = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=2)
    target = small.get_collection("knowledge_base")
    errors = []

    def write(n):
        try:
            for k in range(10):
                target.upsert(ids=[f"t{n}-{k}"], embeddings=[[1.0, float(n), float(k)]],
                              documents=[f"T{n}-{k}"], metadatas=[{"n": n, "k": k}])
        except Exception as e:      # pragma: no cover - reported below
            errors.append(e)

    threads = [threading.Thread(target=write, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(60)
    small.close()
    assert not errors, errors
    assert col.count() == 60


def test_the_tables_are_made_when_missing(client):
    with client._cursor() as cur:
        cur.execute("DROP TABLE az_vector_records, az_vector_collections")
    fresh = vs.PgVectorClient(DSN, password=PASSWORD)
    assert fresh.list_collections() == []
    fresh.close()
    with client._cursor() as cur:
        cur.execute("SELECT count(*) FROM az_vector_collections")
        assert cur.fetchone()[0] == 0


def test_the_role_running_these_tests_is_not_a_superuser_where_ci_says_so(client):
    """CI signs these tests in as the role vectordb/initdb makes for the
    backend (AZ_TEST_EXPECT_APP_ROLE=1): proof that everything above, the
    tables included, needs no superuser."""
    if os.getenv("AZ_TEST_EXPECT_APP_ROLE") != "1":
        pytest.skip("not asked to run as the backend's role")
    with client._cursor() as cur:
        cur.execute("SELECT rolsuper, rolcreatedb, rolcreaterole FROM pg_roles"
                    " WHERE rolname = current_user")
        assert cur.fetchone() == (False, False, False)


# -- the dump ------------------------------------------------------------------


def _load(client, script: bytes) -> None:
    """Load a dump the way psql does, for a suite with no psql: the SQL
    lines run as statements, each COPY block's lines go to COPY FROM STDIN.
    (The runbook's restore loads it with psql itself.)"""
    lines = script.decode("utf-8").split("\n")
    with client._connection() as conn:
        with conn.cursor() as cur:
            i = 0
            while i < len(lines):
                line = lines[i]
                i += 1
                if not line or line.startswith("--") or line.startswith("\\set"):
                    continue
                if line.startswith("COPY ") and line.endswith("FROM stdin;"):
                    block = []
                    while lines[i] != "\\.":
                        block.append(lines[i] + "\n")
                        i += 1
                    i += 1
                    with cur.copy(line[:-len(" FROM stdin;")] + " FROM STDIN") as copy:
                        copy.write("".join(block))
                    continue
                cur.execute(line)


def test_a_dump_puts_the_store_back_whole(client, col):
    _seed(col)
    col.update(ids=["a"], metadatas=[{"quote": "it's \\ \"odd\"\ttab"}])
    other = client.get_or_create_collection("kb_sales", metadata={"m": 1})
    other.add(ids=["s1"], embeddings=[[0.0, 1.0]], documents=["line one\nline two"],
              metadatas=[{"source": "x.md"}])
    before = {c.name: (c.id, c.get(include=["documents", "metadatas", "embeddings"]))
              for c in client.list_collections()}
    buf = io.BytesIO()
    counts = client.dump(buf)
    assert counts == {"collections": 2, "records": 4}
    script = buf.getvalue()
    assert script.startswith(b"-- Architecture Zero vector store dump")
    assert b"TRUNCATE az_vector_records, az_vector_collections;" in script
    assert script.rstrip().endswith(b"COMMIT;")
    _wipe(client)
    _load(client, script)
    after = {c.name: (c.id, c.get(include=["documents", "metadatas", "embeddings"]))
             for c in client.list_collections()}
    assert set(after) == set(before)
    for name, (cid, got) in before.items():
        assert after[name][0] == cid
        assert after[name][1]["ids"] == got["ids"]
        assert after[name][1]["documents"] == got["documents"]
        assert after[name][1]["metadatas"] == got["metadatas"]
        assert np.array_equal(after[name][1]["embeddings"], got["embeddings"])
    assert client.summary()["knowledge_base"]["dimension"] == 3
    # Writes go on after a restore: the row order continues past the loaded rows.
    restored = client.get_collection("knowledge_base")
    restored.upsert(ids=["n"], embeddings=[[0.0, 0.0, 1.0]], documents=["N"],
                    metadatas=[{"s": "n"}])
    assert restored.get(include=[])["ids"] == ["b", "a", "c", "n"]


def test_a_dump_replaces_what_the_store_held(client, col):
    _seed(col)
    buf = io.BytesIO()
    client.dump(buf)
    col.add(ids=["later"], embeddings=[[0.0, 0.0, 1.0]], documents=["L"], metadatas=[{"s": "l"}])
    client.get_or_create_collection("kb_later")
    _load(client, buf.getvalue())
    assert [c.name for c in client.list_collections()] == ["knowledge_base"]
    assert client.get_collection("knowledge_base").get(include=[])["ids"] == ["b", "a", "c"]


# -- the embedder stamp (az_core 1.8.0) ------------------------------------------
# A collection keeps the stamp of the embedder that made its vectors, in a
# column of its own; a client given a stamp provider stamps a collection at
# its first write of vectors and refuses a write from another embedder. Each
# test fails on the code before it (no embedder column, no set_embedder, no
# stamp_provider).

from az_core import embedder_stamp as es  # noqa: E402


def _stamp(version="0.40.19", mode="none", width=3, seed=1.0):
    return es.make("nomic-embed-text", version, mode, [seed, 0.5, 0.25][:width] + [0.0] * (width - 3))


@pytest.fixture
def guarded(client):
    """A second client to the same store, guarding its writes with whatever
    stamp the test puts in `live`."""
    live = {"stamp": _stamp()}
    c = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=2,
                          stamp_provider=lambda: live["stamp"])
    yield c, live
    c.close()


def test_a_new_collection_has_no_stamp_and_every_read_of_it_says_so(client):
    col = client.get_or_create_collection("kb_sales")
    assert col.embedder is None and col.read_embedder() is None
    assert client.embedder_stamps() == {"kb_sales": None}
    assert client.summary()["kb_sales"]["embedder"] is None


def test_set_embedder_stamps_once_and_replaces_only_when_asked(client):
    col = client.get_or_create_collection("kb_sales")
    first, second = _stamp(), _stamp(version="0.40.20")
    assert col.set_embedder(first) == first
    assert col.set_embedder(second) == first                  # kept: the caller compares
    assert client.get_collection("kb_sales").embedder == first
    assert col.set_embedder(second, replace=True) == second
    for read in (client.get_collection("kb_sales"), client.list_collections()[0],
                 client.get_or_create_collection("kb_sales")):
        assert read.embedder == second
    assert client.summary()["kb_sales"]["embedder"] == "nomic-embed-text@0.40.20/none"
    with pytest.raises(ValueError):
        col.set_embedder({"model": "x"})
    assert col.read_embedder() == second


def test_the_first_write_of_vectors_stamps_the_collection(guarded):
    c, live = guarded
    col = c.get_or_create_collection("kb_sales")
    col.upsert(ids=["a"], embeddings=[[1.0, 0.0, 0.0]], documents=["A"], metadatas=[{"s": 1}])
    assert col.embedder == live["stamp"]
    assert c.get_collection("kb_sales").embedder == live["stamp"]


def test_a_write_from_another_embedder_is_refused_and_changes_nothing(guarded):
    c, live = guarded
    col = c.get_or_create_collection("kb_sales")
    col.add(ids=["a"], embeddings=[[1.0, 0.0, 0.0]], documents=["A"], metadatas=[{"s": 1}])
    live["stamp"] = _stamp(version="0.22.1")
    for write in (lambda: col.upsert(ids=["a"], embeddings=[[0.0, 1.0, 0.0]], documents=["X"]),
                  lambda: col.add(ids=["b"], embeddings=[[0.0, 1.0, 0.0]], documents=["B"]),
                  lambda: col.update(ids=["a"], embeddings=[[0.0, 0.0, 1.0]])):
        with pytest.raises(vs.EmbedderMismatchError) as e:
            write()
        msg = str(e.value)
        assert "kb_sales" in msg and "server_version 0.40.19 != 0.22.1" in msg
        assert "nomic-embed-text@0.40.19/none" in msg and "[" not in msg
    got = col.get(include=["documents", "embeddings"])
    assert got["ids"] == ["a"] and got["documents"] == ["A"]
    assert np.allclose(got["embeddings"][0], [1.0, 0.0, 0.0])
    # A write of no vector is not an embedder's: metadata and text still update.
    col.update(ids=["a"], metadatas=[{"s": 2}])
    assert col.get(include=["metadatas"])["metadatas"] == [{"s": 2}]
    # The same embedder again writes, and a stamp check that lets it through does too.
    live["stamp"] = _stamp()
    col.upsert(ids=["a"], embeddings=[[0.0, 1.0, 0.0]], documents=["X"])
    lenient = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=1,
                                stamp_provider=lambda: _stamp(version="0.22.1"),
                                stamp_check=lambda stored, now: [])
    lenient.get_collection("kb_sales").upsert(ids=["b"], embeddings=[[0.0, 0.0, 1.0]],
                                              documents=["B"])
    lenient.close()
    assert col.count() == 2


def test_with_no_live_stamp_a_write_is_neither_guarded_nor_stamped(client):
    c = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=1, stamp_provider=lambda: None)
    col = c.get_or_create_collection("kb_sales")
    col.upsert(ids=["a"], embeddings=[[1.0, 0.0, 0.0]], documents=["A"])
    assert col.read_embedder() is None
    c.close()
    # And a client with no provider at all writes into a stamped collection
    # as it always did: only a client that knows its embedder guards.
    col.set_embedder(_stamp())
    client.get_collection("kb_sales").upsert(ids=["b"], embeddings=[[0.0, 1.0, 0.0]],
                                             documents=["B"])
    assert col.count() == 2


def test_a_dump_carries_each_stamp_back(client, col):
    _seed(col)
    stamp = _stamp()
    col.set_embedder(stamp)
    buf = io.BytesIO()
    client.dump(buf)
    assert b"format 2" in buf.getvalue()
    _wipe(client)
    _load(client, buf.getvalue())
    assert client.get_collection("knowledge_base").embedder == stamp


def test_a_table_made_before_the_stamp_gains_its_column(client):
    with client._cursor() as cur:
        cur.execute("ALTER TABLE az_vector_collections DROP COLUMN embedder")
    fresh = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=1)
    try:
        col = fresh.get_or_create_collection("kb_sales")
        assert col.embedder is None
        col.set_embedder(_stamp())
        assert fresh.embedder_stamps()["kb_sales"]["server_version"] == "0.40.19"
    finally:
        fresh.close()


def test_a_client_told_not_to_make_the_tables_makes_none(client):
    with client._cursor() as cur:
        cur.execute("DROP TABLE az_vector_records, az_vector_collections")
    shy = vs.PgVectorClient(DSN, password=PASSWORD, pool_size=1, create_schema=False)
    try:
        with pytest.raises(psycopg.errors.UndefinedTable):
            shy.list_collections()
        with client._cursor() as cur:
            cur.execute("SELECT to_regclass('az_vector_collections') IS NULL")
            assert cur.fetchone()[0] is True
    finally:
        shy.close()
        vs.PgVectorClient(DSN, password=PASSWORD, pool_size=1).list_collections()


def test_check_embedder_asks_the_guard_without_writing(guarded, client):
    """For a caller that drops rows before it writes their replacements: the
    guard's answer, first, so a refusal leaves the rows where they are."""
    c, live = guarded
    col = c.get_or_create_collection("kb_sales")
    col.check_embedder()                                   # no stamp yet: nothing to refuse
    assert col.read_embedder() is None                     # and asking stamped nothing
    col.add(ids=["a"], embeddings=[[1.0, 0.0, 0.0]], documents=["A"])
    col.check_embedder()                                   # the same embedder
    live["stamp"] = _stamp(version="0.22.1")
    with pytest.raises(vs.EmbedderMismatchError, match="kb_sales"):
        col.check_embedder()
    live["stamp"] = None
    col.check_embedder()                                   # no live stamp: not asked
    client.get_collection("kb_sales").check_embedder()     # no provider: not asked
    assert col.count() == 1
