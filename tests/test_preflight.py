

def test_export_list_with_line_comments(tmp_path):
    """12 Dec run 6: fastify.d.ts writes `FastifyRequest, // './types/request'` inside its export block; the
    name after a comment was swallowed and the coder's correct import was rejected."""
    from factory import preflight
    d = tmp_path / "index.d.ts"
    d.write_text("export type {\n  A, B, // './a'\n  FastifyRequest, // './types/request'\n  FastifyReply, // x\n}\n", encoding="utf-8")
    names = preflight._exports_in(str(d), 1.0)
    assert {"A", "B", "FastifyRequest", "FastifyReply"} <= names
    assert not any("//" in n for n in names)
