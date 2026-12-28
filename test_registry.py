import os
import tempfile
import unittest
from unittest.mock import patch, Mock
import scraper_germany as s


def row(i):
    tags = {'amenity':'fast_food','name':'Burger King'} if i>1 else {'amenity':'charging_station','operator':'EnBW'}
    return dict(type='node',id=i,lat=52.51,lon=13.36+i*.0001,version=3,
                timestamp='2021-01-01T00:00:00Z',tags=tags)


def sample():
    return dict(base=s.stamp(s.utc()),checked=s.stamp(s.utc()),rows=[row(i) for i in range(1,6)])


class Tests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.addCleanup(os.chdir,os.getcwd())
        os.chdir(tmp.name)
        for p in [patch.object(s.time,'sleep'),patch.object(s,'build_strips',return_value=[(52,13,53,14)]),
                  patch.dict(os.environ,{},clear=True),patch.object(s.SESSION,'post')]:
            p.start()
            self.addCleanup(p.stop)

    def test_resume(self):
        with patch.object(s,'fetch',return_value=sample()) as fetch:
            s.baseline()
            s.baseline()
            self.assertEqual(fetch.call_count,1)
            m=s.load('data.json',[])[0]
            self.assertEqual(m['unique_id'],'node1_node2')
            self.assertNotIn('food_osm',m)
            self.assertEqual(sorted(m),sorted(s.PUBLISHED))
            reg=s.load('registry.json',{})['entities']
            self.assertNotIn('region',reg['node2'])
            self.assertNotEqual(reg['node2']['timestamp'],reg['node2']['last_verified'])

    def test_lifecycle(self):
        with patch.object(s,'strip',side_effect=lambda b:[current]):
            current=sample()
            s.baseline()
            current=sample()
            current['rows'].pop(1)
            s.baseline()
            reg=s.load('registry.json',{})
            self.assertEqual(reg['entities']['node2']['state'],'missing')
            reg['entities']['node2']['missing_since']='2020-01-01T00:00:00Z'
            s.save('registry.json',reg)
            s.baseline()
            self.assertEqual(s.load('data.json',[])[0]['unique_id'],'node1_node3')
            current=sample()
            s.baseline()
            self.assertIn(['node2','returned'],s.load('changelog.json',{})['events'])

    def test_bad_region(self):
        with patch.object(s,'strip',return_value=[sample()]):
            s.baseline()
        before=s.load('registry.json',{})
        with patch.object(s,'strip',return_value=[dict(sample(),rows=[row(1),row(2)])]):
            with self.assertRaises(RuntimeError):
                s.baseline()
        self.assertEqual(before,s.load('registry.json',{}))

    def test_timeout_split(self):
        os.mkdir(s.CACHE_DIR)
        with patch.object(s,'fetch',side_effect=[TimeoutError(),sample(),sample()]):
            self.assertEqual(len(s.strip((52,13,53,14))),2)

    def test_reject(self):
        s.save('data.json',[{'old':True}])
        for bad in ({'remark':'timeout','elements':[row(1)]},{'elements':[]},{}):
            r=s.SESSION.post.return_value
            r.status_code=200
            r.json.return_value=dict(bad,osm3s={'timestamp_osm_base':s.stamp(s.utc())})
            with self.assertRaises(RuntimeError):
                s.baseline()
            self.assertEqual(s.load('data.json',[]),[{'old':True}])
            self.assertFalse(os.path.exists('registry.json'))

    def test_retry(self):
        s.SESSION.post.side_effect=[Mock(status_code=502),s.requests.ConnectionError()]
        with self.assertRaises(RuntimeError):
            s.baseline()
        self.assertEqual(s.SESSION.post.call_count,2)

    def test_publish(self):
        with patch.object(s,'strip',return_value=[sample()]):
            s.baseline()
        reg=s.load('registry.json',{})
        self.assertNotIn('region',reg['entities']['node2'])
        self.assertNotIn('osm_base',reg['entities']['node2'])
        size=os.path.getsize('registry.json')
        s.publish()
        self.assertEqual(len(s.load('data.json',[])),1)
        self.assertEqual(os.path.getsize('registry.json'),size)
        text=open('registry.json').read()
        self.assertNotIn(': ',text)
        self.assertNotIn('\n  ',text)
        before=s.load('data.json',[])
        extra=s.load('registry.json',{})
        pair=dict(extra['entities']['node2'],id=90,lat=54.0,lon=12.0)
        extra['entities']['node90']=dict(pair,kind='charger',
            tags={'amenity':'charging_station','operator':'EnBW'})
        extra['entities']['node91']=dict(pair,id=91,lat=54.0001,lon=12.0001,kind='food')
        s.save('registry.json',extra)
        with self.assertRaises(RuntimeError):
            s.publish()
        self.assertEqual(before,s.load('data.json',[]))

    def test_smoke(self):
        with patch.object(s,'fetch',return_value=sample()):
            s.smoke()
        self.assertFalse(os.path.exists('data.json'))

    def test_audit(self):
        with patch.object(s,'strip',return_value=[sample()]):
            s.baseline()
        before=s.load('registry.json',{})
        s.SESSION.post.return_value=Mock(status_code=200, content=b'<osm><meta/><action type="delete"><old><node id="2"/></old></action></osm>')
        s.audit()
        self.assertEqual(before,s.load('registry.json',{}))

    def test_legacy(self):
        m = dict(lat=52,lon=13,charger_id='enbw',food_id='kfc',unique_id='node1_node2')
        other = dict(m,lat=51)
        self.assertEqual(s.legacy_snapshot([m,other],[m])['summary'],{'possible_match':1,'unmatched':1})
        self.assertEqual(s.legacy_snapshot([m,m],[m])['summary'],{'ambiguous':2})
        self.assertEqual(s.legacy_snapshot([m],[m,dict(m,unique_id='node3_node4')])['summary'],{'ambiguous':1})
        self.assertNotIn('last_verified',s.legacy_snapshot([m],[m])['stops'][0])
