import json
from urllib.parse import parse_qs

import pytest
from app import autopilot,db,launches


@pytest.mark.parametrize('name',[
    'uz neyr noga.jpeg','Крео & врач + 50% #1.mp4','cro_{{ad.name}}.jpg',
    r'C:\uploads\doctor.mp4','/tmp/private/doctor.mp4',
])
def test_original_basename_is_a_literal_tracker_value_and_ids_stay_dynamic(name):
    original={'link':'https://tracker.test/a','url_tags':'ad={{ad.id}}&pxl=123&creative_id={{ad.name}}&external_id={{adset.id}}&buyer=and'}
    result=launches.creative_spec(original,name)
    p=parse_qs(result['url_tags'])
    assert p['creative_id']==[name.replace('\\','/').rsplit('/',1)[-1]]
    assert p['ad']==['{{ad.id}}'] and p['external_id']==['{{adset.id}}'] and p['pxl']==['123']
    assert p['buyer']==['and'] and len(p['ktl'][0])==12 and result['link']==original['link']
    assert original['url_tags'].endswith('buyer=and') and '{{ad.name}}' in original['url_tags']
    assert launches.creative_spec(result,name)==result
    if '{{' in name:assert '%7B%7B' in result['url_tags']


def test_custom_creative_parameter_is_respected_and_duplicate_values_are_replaced():
    result=launches.creative_spec({'url_tags':'ad={{ad.id}}&cro=old&cro={{ad.name}}'},'one&two.jpg','cro')
    p=parse_qs(result['url_tags'])
    assert p['cro']==['one&two.jpg'] and 'creative_id' not in p


def test_a_large_filename_is_rejected_instead_of_losing_other_tracker_fields():
    with pytest.raises(launches.LaunchError):
        launches.creative_spec({'url_tags':'ad={{ad.id}}&pxl=123&site={{site_source_name}}'},'я'*500+'.mp4')


@pytest.mark.parametrize('parameter',['ad','pxl','ktl','external_id','ad_campaign_id'])
def test_misconfigured_alias_cannot_overwrite_attribution_identifiers(parameter):
    with pytest.raises(launches.LaunchError):
        launches.creative_spec({'url_tags':'ad={{ad.id}}&pxl=123'},'doctor.mp4',parameter)


def test_existing_autopilot_adsets_show_only_filenames_proven_by_completed_jobs(env):
    autopilot.manage('c1','a','cab','Campaign')
    autopilot.manage('c2','a','cab','Looks like doctor.mp4')
    for sid,cid in [('s1','c1'),('copy1','c1'),('s2','c2')]:
        db.exe('INSERT INTO fb_adsets(adset_id,campaign_id) VALUES (?,?)',(sid,cid))
    jobs=[{'creative':'uz neyr noga.jpeg','campaign_ids':['c1'],'status':'done'},
          {'creative':'wrong.mp4','campaign_ids':['c2'],'status':'failed'}]
    db.exe("INSERT INTO fb_batches(id,jobs,status) VALUES ('b1',?,'done')",(db.jdump(jobs),))
    rows={s['adset_id']:s for s in autopilot.overview()['adsets']}
    assert rows['s1']['creative_name']==rows['copy1']['creative_name']=='uz neyr noga.jpeg'
    assert rows['s2'].get('creative_name') is None


def test_conflicting_or_broken_old_job_metadata_does_not_invent_a_filename(env):
    for bid,name in [('b1','one.jpg'),('b2','two.jpg')]:
        db.exe("INSERT INTO fb_batches(id,jobs,status) VALUES (?,?,'done')",
            (bid,db.jdump([{'creative':name,'campaign_ids':['c1'],'status':'done'}])))
    db.exe("INSERT INTO fb_batches(id,jobs,status) VALUES ('broken','not-json','failed')")
    assert 'c1' not in launches.creative_names_by_campaign()
