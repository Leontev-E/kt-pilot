from app import db, fbtool


def test_all_moderation_issues_are_available_for_search(env):
    for n in range(55):
        db.exe("INSERT INTO fb_ads(ad_id,name,effective_status,updated_at) VALUES (?,?,?,?)",
               (str(n), "Issue " + str(n), "DISAPPROVED", db.now()))
    result = fbtool.account_overview()
    assert len(result["ad_issues"]) == 55
    assert {row["ad_id"] for row in result["ad_issues"]} == {str(n) for n in range(55)}
