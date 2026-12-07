"""Deterministic joint demonstration driven through the command dispatcher."""
from datetime import datetime, timedelta

from .store import decision


class Walk:
    def __init__(self, call, get):
        self.call, self.get = call,get
        self.at = '2031-02-03T23:10:00Z'
        self.until = '2031-02-04T02:00:00Z'
        self.results = []

    def tick(self, minutes=1):
        base = datetime.fromisoformat(self.at.replace('Z', '+00:00'))
        self.at = (base + timedelta(minutes=minutes)).isoformat().replace('+00:00', 'Z')
        return self.at

    def run(self, module, operation, key, actor='lead', reason='OK', **values):
        body = dict(id=key,actor=actor,at=self.at)
        body.update(values)
        result = self.call(module,operation,body)
        if result['reason'] != reason:
            raise RuntimeError(f'{key}: expected {reason}, got {result}')
        self.results.append(result)
        return result

    def rev(self, kind, key):
        return self.get(kind,key)['revision']

    def request(self, key, bracket='north', operator='operator-a', area=3, weight=4, action='install', **extra):
        return self.run('mount','request',key,operator,bracket=bracket,operator=operator,area=area,weight=weight,
                        device='unit-'+operator,work_order='ticket-'+key,action=action,**extra)

    def reserve(self,key,reason='OK'):
        return self.run('mount','reserve','permit-'+key,request=key,revision=self.rev('request',key),until=self.until,reason=reason)

    def permit(self,key,plan,person,request=None,reason='OK'):
        fields = dict(request=request,mount_permit='permit-'+request) if request else {}
        return self.run('crew','permit',key,plan=plan,leader='lead',crew=[person],until=self.until,reason=reason,**fields)

    def enter(self,key,job,person,reason='OK'):
        return self.run('crew','enter',key,person,job=job,revision=self.rev('job',job),person=person,reason=reason)

    def start(self,key,request,job,person,generation):
        return self.run('mount','start',key,person,request=request,revision=self.rev('request',request),permit='permit-'+request,
                        job=job,job_revision=self.rev('job',job),generation=generation)

    def receipt(self,key,start,generation,bracket,action,reason='OK',**extra):
        return self.run('mount','receipt',key,'field',start=start,generation=generation,bracket=bracket,
                        action=action,evidence='field-'+key,reason=reason,**extra)

    def move(self,key,job,person,source,target,reason='OK'):
        from .crew import position_key
        return self.run('crew','move',key,person,job=job,revision=self.rev('job',job),person=person,
                        position_revision=self.rev('position',position_key(job,person)),source=source,target=target,
                        evacuate=True,reason=reason)

    def exit(self,key,job,person):
        from .crew import position_key
        return self.run('crew','exit',key,person,job=job,revision=self.rev('job',job),person=person,
                        position_revision=self.rev('position',position_key(job,person)),evidence='ground-'+key)

    def install(self,key,generation,bracket,person,operator,leave=True):
        layer = 'high' if bracket == 'north' else 'low'
        self.request(key,bracket,operator)
        self.reserve(key)
        job = 'job-'+key
        self.permit(job,layer+'-install',person,key)
        self.enter('enter-'+key,job,person)
        self.start('start-'+key,key,job,person,generation)
        self.receipt('fix-'+key,'start-'+key,generation,bracket,'fix')
        self.receipt('accepted-'+key,'start-'+key,generation,bracket,'accept')
        if leave:
            self.exit('exit-'+key,job,person)

    def defect(self):
        return self.run('structure','defect','rust',type='corrosion',components={'joint':'joint-v0'},evidence='observation')

    def reinforce(self):
        self.run('structure','reinforce','order',action='open',defect='rust',components=['joint'])
        self.run('structure','reinforce','material',actor='builder',action='install',defect='rust',order='order',
                 revision=self.rev('order','order'),component='joint',previous='joint-v0',batch='batch-train',evidence='fasteners')
        self.run('structure','reinforce','close',action='close',defect='rust',order='order',revision=self.rev('order','order'))
        self.run('structure','reinforce','candidate',action='candidate',defect='rust',order='order',revision=self.rev('order','order'))

    def inspect(self,key,version='material',reason='OK'):
        return self.run('structure','verify',key,'inspector',defect='rust',component='joint',version=version,
                        material='material',evidence='torque-'+key,torque={'a':8,'b':14},reason=reason)

    def tail_id(self,start,generation):
        from .ground import tail_key
        return tail_key(start, generation)

    def open_ground_tail(self,key,generation,bracket='north',person='tech-high',plan='high-install'):
        """Drive a real install through start, then evacuate and exit to open tail work."""
        self.request(key,bracket)
        self.reserve(key)
        job = 'job-'+key
        self.permit(job,plan,person,key)
        self.enter('enter-'+key,job,person)
        start = 'start-'+key
        self.start(start,key,job,person,generation)
        self.move('move-'+key,job,person,bracket == 'north' and 'high' or 'low','landing')
        self.exit('exit-'+key,job,person)
        return start, self.tail_id(start, generation)

    def ground_propose(self,key,tail,rev,incoming='relief',actor='lead',reason='OK',until=None):
        return self.run('ground','handoff',key,actor,action='propose',tail=tail,tail_revision=rev,
                        incoming=incoming,until=until or self.until,reason=reason)

    def ground_confirm(self,key,tail,tail_revision,proposal,proposal_revision,actor='relief',reason='OK'):
        return self.run('ground','handoff',key,actor,action='confirm',tail=tail,tail_revision=tail_revision,
                        proposal=proposal,proposal_revision=proposal_revision,reason=reason)

    def ground_close(self,key,tail,rev,receipt,actor='relief',reason='OK'):
        return self.run('ground','closeout',key,actor,tail=tail,tail_revision=rev,receipt=receipt,reason=reason)


def encounter(w):
    w.install('first','gen-a','north','tech-high','operator-a')
    w.request('pending','east','operator-b')
    w.reserve('pending')
    w.permit('install-pending','low-install','tech-low','pending')
    w.defect()
    w.enter('blocked-entry','install-pending','tech-low','JOB_INACTIVE')
    w.permit('independent-survey','side-survey','scout')
    w.enter('survey-entry','independent-survey','scout')
    w.run('mount','withdraw','cancel','operator-b',request='pending',revision=w.rev('request','pending'))


def demo(db):
    from .__main__ import dispatch
    from .store import Store
    w = Walk(lambda module,action,body: dispatch(db,module,action,body), Store(db).get)
    encounter(w)
    w.reinforce()
    w.at = '2031-02-03T23:20:00Z'
    w.inspect('proof-one')
    w.run('structure','accept','signed-a','operator-a',generation='gen-a',config='accepted-first',proof='proof-one')
    w.run('structure','revoke','revocation',inspection='proof-one',revision=w.rev('inspection','proof-one'),evidence='review-finding')
    w.inspect('wrong-version','joint-v0','COMPONENT_VERSION_MISMATCH')
    w.inspect('proof-two')
    w.run('structure','restore','restore-a','operator-a',generation='gen-a',config='accepted-first',proof='proof-two',revision=w.rev('delivery','gen-a'))
    return decision(seq=w.results[-1]['seq'],steps=w.results)
